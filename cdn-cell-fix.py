#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Make Playden ask Steam for *this network's* content servers, and follow the hop they answer with.

Six separate faults keep a download from finishing on a console in China, and this script fixes all six.

1. The cell is thrown away. At logon Steam's CM answers with a cell id: the region whose caches are near
   this console. Playden decodes that answer (src/steam/backend/cm_messages.cpp:144), keeps it in
   `logon_->cell_id` -- and then drops it. Nothing ever writes it to the stored session, so every
   content-server request is made for cell 0, which is "Steam, guess from the address this request comes
   from", and every install, update and speed test gets the same generic list: the overseas caches, which
   are throttled or blocked in China. The fix makes the logon remember the cell (process-wide, because a
   cell belongs to the network rather than to an account) and uses it everywhere a cell is sent: the CM
   directory, the CDN directory during installs and updates, and the Settings page.

2. The hop those caches answer with is refused. Without a cell, the list is empty in China; with the
   right cell, the near caches are listed but they do not serve depot bytes themselves. They answer 302
   with the signed URL of the cache that does -- the official client logs "CChunkRequestRedirectHandler --
   allowing redirects to 'http://yif.gdtstream.com/depot/...'" -- and Playden sets CURLOPT_FOLLOWLOCATION
   to 0 (src/steam/backend/http_client.cpp), so every manifest and chunk request is a hard failure at
   zero bytes (install.log: "manifest unavailable http=302").

   The fix takes that hop itself, as a new request, instead of letting libcurl do it. The console resolves
   every request host through sceNetResolverStartNtoa and hands the result to libcurl as CURLOPT_RESOLVE
   (src/steam/backend/native_network.cpp); a host libcurl discovers on its own never goes through that
   resolver, and with CURLOPT_NOSIGNAL the blocking lookup it falls back to is not bounded by the request
   timeout -- which is how an earlier build sat in the manifest phase until the app had to be killed. One
   hop re-issued as an ordinary request keeps the console's resolver, the 120 s manifest budget, the 15 s
   plain-HTTP connect budget and the failure text ("http=302 host=... addr=...") on every attempt. Hops are
   capped at 3, only http/https targets are taken, only for requests that already opted into plain HTTP,
   and only for hosts that could have come from Steam's directory. The HTTPS path stays redirect-free.

3. The caches refuse requests that carry no token. The near caches Steam lists in China answer 403 to a
   manifest or chunk request that does not carry the token Steam issues for that depot on that host
   (install.log: "manifest unavailable http=403 host=gstore.val.smogfly.com addr=39.135.70.93"). The
   official client and DepotDownloader fetch the token with ContentServerDirectory.GetCDNAuthToken and
   send it in the query string; Playden never asked for one. The fix asks, once per depot and host,
   through the CM session an install already holds, and repeats a refused request with the token --
   first as the whole query ("?<token>"), which is the form SteamKit sends, then as "?t=<token>". A token
   Steam hands out is kept for the rest of the run, and the child CdnClients the download workers
   create are given the same source, so chunks are retried too.

4. The region's own caches cannot be used at all. Even with the token the near caches answer 403 or 500
   to manifest requests (install.log: "manifest unavailable http=403 host=gstore.val.smogfly.com
   addr=39.135.71.93 auth=query auth=t"), and asking the same directory for cell 0 from that network
   returns those same three entries. Another cell still lists the overseas SteamPipe caches -- HTTPS, no
   token, reachable -- so the fix asks cells 1, 2 and 3 for them whenever a region lists plain-HTTP caches
   only, puts them ahead of the region's own order, and reads "cell=N" from dev/download-tuning.txt so a
   cell can be pinned without another build.

5. The Settings page gets no server list. It asks the CDN directory once with a 15 s budget and keeps
   nothing, while that request already takes about 8 s from China, so one slow answer leaves "Download
   server" empty for the rest of the session and nothing says why. The fix asks twice, falls back to the
   China caches Steam has listed on this console before, and logs "server-list failed <reason>".

6. One connection, one throttled stream. With the overseas caches in hand the download runs, but at
   about 0.16 MB/s: install.log shows 7 chunks in 46 s, one server taking all 8 big requests
   (valve@0: req=8 mb=7 ms=77514 -- roughly 90 KB/s per connection), because every worker starts its
   chunks on the same `primary` server. A long route usually throttles each connection, not the total,
   so the fix lets a worker start on its own server -- "spread=N" in dev/download-tuning.txt, and the
   "slow network" preference asks for 12 slots over 12 servers -- and raises the slot cap from 8 to 16.

Run it from the repository root (or pass --repo):

    python3 cdn-cell-fix.py                     # the fix: 47 edits over 14 files (48 replacements)
    python3 cdn-cell-fix.py --allow-plain-http  # + keep plain-HTTP caches listed: 2 more edits (15 files)
    python3 cdn-cell-fix.py --revert            # undo the fix

--revert undoes the edits newest first, because some of them sit inside the text of others.

Every edit is exact text and has to apply exactly once (twice for one duplicated block). If the sources
have moved on, the script stops, names the file and the edit, and leaves every file untouched -- it
writes nothing until all edits are known to apply.
"""

import argparse
import pathlib
import sys

FIX = "fix"
FIX_PLAIN = "fix+plain"

# (level, path, marker that only the patched sources carry, expected occurrences, old, new)
EDITS = [
    # --- the cell the logon named, kept for the whole process ------------------------------------
    (
        FIX,
        "src/steam/backend/cm_client.h",
        "std::uint32_t KnownCellId();",
        1,
        "bool CmBackoffActive();\nvoid ResetCmBackoff();\n",
        "bool CmBackoffActive();\nvoid ResetCmBackoff();\n"
        "\n"
        "// The content-network cell (the Steam region whose caches are near this console's network) that\n"
        "// the last successful logon named, or 0 before one. Process-wide, because a cell belongs to the\n"
        "// network and not to an account, and because the CM directory, the CDN directory and the Settings\n"
        "// page all have to ask about the same region. Steam's own clients keep it across runs; here each\n"
        "// run learns it again at its first logon.\n"
        "std::uint32_t KnownCellId();\n"
        "void RememberCellId(std::uint32_t cell_id);\n",
    ),
    (
        FIX,
        "src/steam/backend/cm_client.cpp",
        "g_known_cell_id",
        1,
        "// Process-wide backoff after Steam refuses a logon for a reason that isn't the credentials.\n"
        "std::mutex g_backoff_mutex;\n",
        "// Process-wide backoff after Steam refuses a logon for a reason that isn't the credentials.\n"
        "std::mutex g_backoff_mutex;\n"
        "// See KnownCellId: the cell the last logon named, so everything that asks Steam where the near\n"
        "// caches are can ask about the right region.\n"
        "std::atomic<std::uint32_t> g_known_cell_id{0};\n",
    ),
    (
        FIX,
        "src/steam/backend/cm_client.cpp",
        "void RememberCellId(std::uint32_t cell_id) {",
        1,
        "const char* CmErrorName(CmError error) {\n",
        "std::uint32_t KnownCellId() { return g_known_cell_id.load(std::memory_order_relaxed); }\n"
        "\n"
        "void RememberCellId(std::uint32_t cell_id) {\n"
        "  if (cell_id != 0) g_known_cell_id.store(cell_id, std::memory_order_relaxed);\n"
        "}\n"
        "\n"
        "const char* CmErrorName(CmError error) {\n",
    ),
    (
        FIX,
        "src/steam/backend/cm_client.cpp",
        "RememberCellId(logon_->cell_id);",
        1,
        "    if (logon_->eresult != cm::kEResultOk)\n"
        "      return cm::CredentialRefusal(logon_->eresult) ? CmError::kRejected : CmError::kNetwork;\n"
        "    heartbeat_seconds_ = logon_->heartbeat_seconds;\n",
        "    if (logon_->eresult != cm::kEResultOk)\n"
        "      return cm::CredentialRefusal(logon_->eresult) ? CmError::kRejected : CmError::kNetwork;\n"
        "    // The region Steam put this console in decides which content servers it is offered later.\n"
        "    RememberCellId(logon_->cell_id);\n"
        "    heartbeat_seconds_ = logon_->heartbeat_seconds;\n",
    ),
    # --- the cell goes out with the CM directory request -----------------------------------------
    (
        FIX,
        "src/steam/backend/cm_client.cpp",
        "&cellid=",
        1,
        '  request.url =\n'
        '      "https://api.steampowered.com/ISteamDirectory/GetCMListForConnect/v1/"\n'
        '      "?cmtype=websockets&maxcount=16&format=json";\n',
        "  // cellid asks for a CM near this network, the way Steam's clients do; with nothing known yet, 0\n"
        "  // lets the directory answer for the address the request comes from.\n"
        '  request.url =\n'
        '      "https://api.steampowered.com/ISteamDirectory/GetCMListForConnect/v1/"\n'
        '      "?cmtype=websockets&maxcount=16&format=json&cellid=" +\n'
        "      std::to_string(stored.cell_id.value_or(KnownCellId()));\n",
    ),
    # --- installs and updates: the CDN directory, and a log line saying which cell was used ------
    (
        FIX,
        "src/steam/backend/depot_installer.cpp",
        "servers-cell=",
        2,
        "  const auto listed = hooks_.servers(session.cell_id.value_or(0), cancel, &servers);\n",
        "  // A cell belongs to the network, not the account, so it is never in the stored session: fall back\n"
        "  // to what this run's logon learned, or Steam answers for cell 0 and the near caches stay unseen.\n"
        "  const auto cell_id = session.cell_id.value_or(KnownCellId());\n"
        '  if (hooks_.trace) hooks_.trace(("servers-cell=" + std::to_string(cell_id)).c_str());\n'
        "  const auto listed = hooks_.servers(cell_id, cancel, &servers);\n",
    ),
    # --- the Settings page lists and tests the same cell's servers -------------------------------
    (
        FIX,
        "src/steam/backend/download_server_source.cpp",
        "cdn_.Servers(KnownCellId()",
        1,
        "  if (cdn_.Servers(0, cancel, &listed) != CdnError::kNone || cancel) return false;\n",
        "  if (cdn_.Servers(KnownCellId(), cancel, &listed) != CdnError::kNone || cancel) return false;\n",
    ),
    # --- one hop to the cache that really serves the bytes: helpers --------------------
    (
        FIX,
        "src/steam/backend/cdn_client.cpp",
        "kMaxCdnRedirectHops",
        1,
        "std::string Scheme(const ContentServer& server) { return server.https ? \"https://\" : \"http://\"; }\n"
        "\n"
        "}  // namespace\n",
        "std::string Scheme(const ContentServer& server) { return server.https ? \"https://\" : \"http://\"; }\n"
        "\n"
        "// How many hops a plain-HTTP cache may hand a request to before the request fails where it is.\n"
        "constexpr std::uint32_t kMaxCdnRedirectHops = 3;\n"
        "// Bounds connecting for a plain-HTTP request: a directory entry can name a host that accepts the connection\n"
        "// and then never answers, and the whole budget of a manifest is not the place to find that out.\n"
        "constexpr std::uint32_t kPlainConnectTimeoutMs = 15'000;\n"
        "\n"
        "// The host part of an absolute URL, for a log line (empty when the text is not one).\n"
        "std::string HostOfUrl(const std::string& url) {\n"
        "  const auto scheme = url.find(\"://\");\n"
        "  if (scheme == std::string::npos) return {};\n"
        "  const auto begin = scheme + 3;\n"
        "  const auto end = url.find_first_of(\"/?#\", begin);\n"
        "  std::string host = url.substr(begin, end == std::string::npos ? std::string::npos : end - begin);\n"
        "  const auto colon = host.rfind(':');\n"
        "  if (colon != std::string::npos) host.erase(colon);\n"
        "  return host;\n"
        "}\n"
        "\n"
        "bool HeaderNamed(const std::string& name, const char* wanted) {\n"
        "  std::string lower = name;\n"
        "  for (auto& c : lower)\n"
        "    if (c >= 'A' && c <= 'Z') c += 'a' - 'A';\n"
        "  return lower == wanted;\n"
        "}\n"
        "\n"
        "bool TrimSpace(std::string& text) {\n"
        "  const auto begin = text.find_first_not_of(\" \\t\\r\\n\");\n"
        "  if (begin == std::string::npos) {\n"
        "    text.clear();\n"
        "    return false;\n"
        "  }\n"
        "  text = text.substr(begin, text.find_last_not_of(\" \\t\\r\\n\") - begin + 1);\n"
        "  return true;\n"
        "}\n"
        "\n"
        "// Where a cache that answered 302 points, when this client may fetch it: an absolute http:// or https:// URL\n"
        "// whose host is a name the directory itself could have listed. A request that did not opt into plain HTTP\n"
        "// never follows a hop to plain HTTP, and a hop to anywhere else is not one this client takes.\n"
        "std::string RedirectTarget(const HttpResponse& response, bool plain_http) {\n"
        "  if (response.error != HttpError::kNone) return {};\n"
        "  if (response.status_code != 301 && response.status_code != 302 && response.status_code != 303 &&\n"
        "      response.status_code != 307 && response.status_code != 308)\n"
        "    return {};\n"
        "  for (const auto& [name, value] : response.headers) {\n"
        "    if (!HeaderNamed(name, \"location\")) continue;\n"
        "    std::string location = value;\n"
        "    if (!TrimSpace(location) || location.size() > 2048) return {};\n"
        "    const bool https = location.compare(0, 8, \"https://\") == 0;\n"
        "    const bool plain = !https && location.compare(0, 7, \"http://\") == 0;\n"
        "    if (!https && !plain) return {};\n"
        "    if (plain && !plain_http) return {};\n"
        "    if (!ValidCdnHost(HostOfUrl(location))) return {};\n"
        "    return location;\n"
        "  }\n"
        "  return {};\n"
        "}\n"
        "\n"
        "}  // namespace\n",
    ),
    # --- every request the hop makes is resolved by the console, and bounded -----------
    (
        FIX,
        "src/steam/backend/cdn_client.cpp",
        "if (plain_http) request.connect_timeout_ms = kPlainConnectTimeoutMs;",
        1,
        "CdnError CdnClient::Get(const std::string& url, std::size_t max_bytes, std::uint32_t timeout_ms,\n"
        "                        const std::atomic<bool>& cancel, std::vector<std::uint8_t>* out, bool plain_http,\n"
        "                        bool depot_manifest) {\n"
        "  HttpRequest request;\n"
        "  request.url = url;\n"
        "  request.allow_plain_http = plain_http;\n"
        "  request.depot_manifest = depot_manifest;\n"
        "  request.headers = {{\"User-Agent\", \"Valve/Steam HTTP Client 1.0\"}};\n"
        "  request.timeout_ms = timeout_ms;\n"
        "  request.max_response_bytes = max_bytes;\n"
        "  HttpResponse response;\n"
        "  if (perform_) {\n"
        "    response = perform_(request, cancel);\n"
        "  } else {\n"
        "    if (ca_bundle_.empty()) return CdnError::kProtocol;\n"
        "    if (!http_) http_ = std::make_unique<HttpClient>(ca_bundle_);\n"
        "    response = http_->Perform(request, cancel);\n"
        "  }\n"
        "  const auto error = FromHttp(response);\n"
        "  ++stats_.requests;\n"
        "  if (error != CdnError::kNone) ++stats_.failures;\n"
        "  stats_.resolve_ms += response.timing.resolve_ms;\n"
        "  stats_.connect_ms += response.timing.connect_ms;\n"
        "  stats_.tls_ms += response.timing.tls_ms;\n"
        "  stats_.first_byte_ms += response.timing.first_byte_ms;\n"
        "  stats_.total_ms += response.timing.total_ms;\n"
        "  stats_.new_connections += response.timing.new_connections;\n"
        "  stats_.bytes += std::max<std::uint64_t>(response.timing.body_bytes, response.body.size());\n"
        "  if (error == CdnError::kNone) {\n"
        "    *out = std::move(response.body);\n"
        "  } else {\n"
        "    last_failure_ = response.ok() ? \"http=\" + std::to_string(response.status_code)\n"
        "                                  : std::string(\"transport=\") + HttpFailureName(response);\n"
        "  }\n"
        "  return error;\n"
        "}\n",
        "CdnError CdnClient::Get(const std::string& url, std::size_t max_bytes, std::uint32_t timeout_ms,\n"
        "                        const std::atomic<bool>& cancel, std::vector<std::uint8_t>* out, bool plain_http,\n"
        "                        bool depot_manifest) {\n"
        "  // A region that is offered plain-HTTP caches only (China) does not serve depot bytes itself: the cache\n"
        "  // answers 302 with the signed URL of the one that does, and the official client follows that hop (its\n"
        "  // content log names it \"CChunkRequestRedirectHandler\"). This client follows it as requests of its own,\n"
        "  // because the console resolves each request host before the transport runs: a hop the transport followed\n"
        "  // would be resolved by the transport instead. An HTTPS request is never redirected at all.\n"
        "  std::string target = url;\n"
        "  for (std::uint32_t hop = 0;; ++hop) {\n"
        "    HttpRequest request;\n"
        "    request.url = target;\n"
        "    request.allow_plain_http = plain_http;\n"
        "    request.depot_manifest = depot_manifest;\n"
        "    request.headers = {{\"User-Agent\", \"Valve/Steam HTTP Client 1.0\"}};\n"
        "    request.timeout_ms = timeout_ms;\n"
        "    request.max_response_bytes = max_bytes;\n"
        "    // Connecting is bounded on the plain path, so a cache that only takes connections fails fast instead of\n"
        "    // holding the manifest phase; the transfer itself keeps the whole budget it was given.\n"
        "    if (plain_http) request.connect_timeout_ms = kPlainConnectTimeoutMs;\n"
        "    HttpResponse response;\n"
        "    if (perform_) {\n"
        "      response = perform_(request, cancel);\n"
        "    } else {\n"
        "      if (ca_bundle_.empty()) return CdnError::kProtocol;\n"
        "      if (!http_) http_ = std::make_unique<HttpClient>(ca_bundle_);\n"
        "      response = http_->Perform(request, cancel);\n"
        "    }\n"
        "    const auto error = FromHttp(response);\n"
        "    ++stats_.requests;\n"
        "    if (error != CdnError::kNone) ++stats_.failures;\n"
        "    stats_.resolve_ms += response.timing.resolve_ms;\n"
        "    stats_.connect_ms += response.timing.connect_ms;\n"
        "    stats_.tls_ms += response.timing.tls_ms;\n"
        "    stats_.first_byte_ms += response.timing.first_byte_ms;\n"
        "    stats_.total_ms += response.timing.total_ms;\n"
        "    stats_.new_connections += response.timing.new_connections;\n"
        "    stats_.bytes += std::max<std::uint64_t>(response.timing.body_bytes, response.body.size());\n"
        "    if (error == CdnError::kNone) {\n"
        "      *out = std::move(response.body);\n"
        "      return error;\n"
        "    }\n"
        "    // The host and the address are in the install log: a cache that answered 403, and the address the console\n"
        "    // resolved for it, is what tells a blocked or throttled CDN from a stale directory entry.\n"
        "    last_failure_ = response.ok() ? \"http=\" + std::to_string(response.status_code) + \" host=\" + HostOfUrl(target) +\n"
        "                                        (response.address.empty() ? \"\" : \" addr=\" + response.address)\n"
        "                                  : std::string(\"transport=\") + HttpFailureName(response);\n"
        "    const auto location = RedirectTarget(response, plain_http);\n"
        "    if (!plain_http || error != CdnError::kProtocol || location.empty() ||\n"
        "        hop + 1 >= kMaxCdnRedirectHops)\n"
        "      return error;\n"
        "    if (cancel.load(std::memory_order_acquire)) return CdnError::kCanceled;\n"
        "    target = location;\n"
        "  }\n"
        "}\n",
    ),
    # --- a plain-HTTP region still installs if its caches refuse: worldwide list -------
    (
        FIX,
        "src/steam/backend/depot_installer.cpp",
        "const bool plain_only = listed == CdnError::kNone",
        1,
        "  hooks_.servers = [&cdn, manifest_problem](std::uint32_t cell, const std::atomic<bool>& cancel,\n"
        "                                            std::vector<ContentServer>* out) {\n"
        "    manifest_problem->clear();  // a manifest problem from an earlier run must not hide why this list failed\n"
        "    return cdn.Servers(cell, cancel, out);\n"
        "  };\n",
        "  hooks_.servers = [&cdn, manifest_problem](std::uint32_t cell, const std::atomic<bool>& cancel,\n"
        "                                            std::vector<ContentServer>* out) {\n"
        "    manifest_problem->clear();  // a manifest problem from an earlier run must not hide why this list failed\n"
        "    const auto listed = cdn.Servers(cell, cancel, out);\n"
        "    // A region offered plain-HTTP caches only (China) can list caches whose bytes never arrive; the worldwide\n"
        "    // list follows them, so an install there still moves instead of stopping at zero. The region's own order\n"
        "    // stays first, and the fastest race still decides which server serves a download.\n"
        "    const bool plain_only = listed == CdnError::kNone &&\n"
        "        std::none_of(out->begin(), out->end(), [](const ContentServer& server) { return server.https; });\n"
        "    if (cell != 0 && plain_only && !cancel.load(std::memory_order_acquire)) {\n"
        "      std::vector<ContentServer> worldwide;\n"
        "      if (cdn.Servers(0, cancel, &worldwide) == CdnError::kNone)\n"
        "        for (auto& server : worldwide)\n"
        "          if (std::none_of(out->begin(), out->end(),\n"
        "                           [&server](const ContentServer& kept) { return kept.vhost == server.vhost; }))\n"
        "            out->push_back(std::move(server));\n"
        "    }\n"
        "    return listed;\n"
        "  };\n",
    ),
    # --- optional second attempt: keep plain-HTTP caches listed after the HTTPS ones --------------
    (
        FIX_PLAIN,
        "src/steam/backend/cdn_client.cpp",
        "usable.push_back(std::move(server));",
        1,
        "  // Plain HTTP only when the directory offers nothing better.\n"
        "  if (usable.empty()) usable = std::move(plain);\n"
        "  if (usable.empty()) {\n"
        '    last_failure_ = "servers=" + std::to_string(listed) + " usable=0";\n'
        "    return CdnError::kProtocol;\n"
        "  }\n"
        "  std::stable_sort(usable.begin(), usable.end(),\n"
        "                   [](const ContentServer& left, const ContentServer& right) { return left.load < right.load; });\n",
        "  // Plain HTTP is never preferred, but a region that lists its own caches as plain-HTTP only (China\n"
        "  // does) keeps them here instead of losing them the moment one HTTPS server is listed too: they\n"
        "  // follow the HTTPS caches in load order, so the race over the servers still decides.\n"
        "  if (usable.empty()) usable = std::move(plain);\n"
        "  if (usable.empty()) {\n"
        '    last_failure_ = "servers=" + std::to_string(listed) + " usable=0";\n'
        "    return CdnError::kProtocol;\n"
        "  }\n"
        "  std::stable_sort(usable.begin(), usable.end(),\n"
        "                   [](const ContentServer& left, const ContentServer& right) { return left.load < right.load; });\n"
        "  std::stable_sort(plain.begin(), plain.end(),\n"
        "                   [](const ContentServer& left, const ContentServer& right) { return left.load < right.load; });\n"
        "  for (auto& server : plain)\n"
        "    if (std::none_of(usable.begin(), usable.end(),\n"
        "                     [&server](const ContentServer& kept) { return kept.vhost == server.vhost; }))\n"
        "      usable.push_back(std::move(server));\n",
    ),
    (
        FIX_PLAIN,
        "tests/cdn_client_test.cpp",
        "assert(servers.size() == 3);",
        1,
        "  // The plain-HTTP server is left out while HTTPS servers are listed, even with the lowest load.\n"
        "  assert(servers.size() == 2);\n"
        "  assert(servers[0].host == \"a.example.invalid\" && servers[0].vhost == \"a.example.invalid\" && servers[0].https);\n"
        "  assert(servers[1].vhost == \"vb.example.invalid\" && servers[1].https);\n",
        "  // HTTPS caches come first whatever the load; a plain-HTTP server stays listed after them, because a\n"
        "  // region that lists only plain-HTTP caches (China) would otherwise keep none once one HTTPS one is up.\n"
        "  assert(servers.size() == 3);\n"
        "  assert(servers[0].host == \"a.example.invalid\" && servers[0].vhost == \"a.example.invalid\" && servers[0].https);\n"
        "  assert(servers[1].vhost == \"vb.example.invalid\" && servers[1].https);\n"
        "  assert(servers[2].host == \"c.example.invalid\" && !servers[2].https);\n",
    ),
    (
        FIX,
        'src/steam/backend/cm_messages.h',
        'EncodeCdnAuthTokenRequest',
        1,
        'bool DecodeManifestRequestCodeResponse(const std::vector<std::uint8_t>& body, std::uint64_t* code);\n'
        '',
        'bool DecodeManifestRequestCodeResponse(const std::vector<std::uint8_t>& body, std::uint64_t* code);\n'
        '\n'
        '// ContentServerDirectory.GetCDNAuthToken#1: the token a content server in China wants on every\n'
        '// manifest and chunk request it serves (the caches it lists for that region answer 403 without it).\n'
        '// `expiration` is the unix time Steam stops accepting it.\n'
        'std::vector<std::uint8_t> EncodeCdnAuthTokenRequest(std::uint32_t depot_id, std::string_view host_name,\n'
        '                                                    std::uint32_t app_id);\n'
        'bool DecodeCdnAuthTokenResponse(const std::vector<std::uint8_t>& body, std::string* token,\n'
        '                                std::uint32_t* expiration);\n'
        '',
    ),
    (
        FIX,
        'src/steam/backend/cm_messages.cpp',
        'DecodeCdnAuthTokenResponse(const std::vector<std::uint8_t>& body, std::string* token',
        1,
        'std::vector<std::uint8_t> EncodeFreeLicenseRequest(const std::vector<std::uint32_t>& app_ids) {\n'
        '',
        'std::vector<std::uint8_t> EncodeCdnAuthTokenRequest(std::uint32_t depot_id, std::string_view host_name,\n'
        '                                                    std::uint32_t app_id) {\n'
        '  proto::Writer body;\n'
        '  body.AddVarint(1, depot_id);\n'
        '  body.AddString(2, std::string(host_name));\n'
        '  body.AddVarint(3, app_id);\n'
        '  return body.bytes();\n'
        '}\n'
        '\n'
        'bool DecodeCdnAuthTokenResponse(const std::vector<std::uint8_t>& body, std::string* token,\n'
        '                                std::uint32_t* expiration) {\n'
        '  proto::Reader reader(body, kLimits);\n'
        '  proto::Field field;\n'
        '  std::string value;\n'
        '  std::uint32_t expires = 0;\n'
        '  bool have_token = false;\n'
        '  while (reader.Next(&field)) {\n'
        '    if (field.number == 1) {\n'
        '      if (!IsBytes(field) || field.size > 4096) return false;\n'
        '      value.assign(reinterpret_cast<const char*>(field.data), field.size);\n'
        '      have_token = true;\n'
        '    } else if (field.number == 2) {\n'
        '      if (!IsVarint(field)) return false;\n'
        '      expires = static_cast<std::uint32_t>(field.value);\n'
        '    }\n'
        '  }\n'
        '  // A reply without a token is a refusal: the caller treats an empty token as "Steam gave me none".\n'
        '  if (!reader.ok() || !have_token) return false;\n'
        '  *token = std::move(value);\n'
        '  *expiration = expires;\n'
        '  return true;\n'
        '}\n'
        '\n'
        'std::vector<std::uint8_t> EncodeFreeLicenseRequest(const std::vector<std::uint32_t>& app_ids) {\n'
        '',
    ),
    (
        FIX,
        'src/steam/backend/cm_client.h',
        'struct CdnAuthToken {',
        1,
        'struct TokenRenewal {\n'
        '  CmError error = CmError::kProtocol;\n'
        '  std::string access_token;\n'
        '  std::optional<std::string> refresh_token;  // present only when Steam rotated it\n'
        '  bool ok() const { return error == CmError::kNone; }\n'
        '};\n'
        '',
        'struct TokenRenewal {\n'
        '  CmError error = CmError::kProtocol;\n'
        '  std::string access_token;\n'
        '  std::optional<std::string> refresh_token;  // present only when Steam rotated it\n'
        '  bool ok() const { return error == CmError::kNone; }\n'
        '};\n'
        '\n'
        "// A content server's token for one depot (ContentServerDirectory.GetCDNAuthToken#1). The caches Steam\n"
        '// lists in China refuse a manifest or chunk request that does not carry one.\n'
        'struct CdnAuthToken {\n'
        '  CmError error = CmError::kProtocol;\n'
        '  std::string token;\n'
        '  std::uint32_t expires_unix = 0;\n'
        '  bool ok() const { return error == CmError::kNone && !token.empty(); }\n'
        '};\n'
        '',
    ),
    (
        FIX,
        'src/steam/backend/cm_client.h',
        'CdnAuthToken FetchCdnAuthToken(',
        1,
        '  TokenRenewal RenewAccessToken(const StoredSession& session, const std::atomic<bool>& cancel);\n'
        '',
        '  TokenRenewal RenewAccessToken(const StoredSession& session, const std::atomic<bool>& cancel);\n'
        '\n'
        '  // The token a content cache in China wants on its manifest and chunk requests, for one depot on one\n'
        '  // host. One CM call: the caller keeps it (a token is per host and outlives a single request).\n'
        '  CdnAuthToken FetchCdnAuthToken(const StoredSession& session, std::uint32_t app_id, std::uint32_t depot_id,\n'
        '                                 const std::string& host, const std::atomic<bool>& cancel);\n'
        '',
    ),
    (
        FIX,
        'src/steam/backend/cm_client.cpp',
        'CmClient::FetchCdnAuthToken',
        1,
        'DepotAccessResult CmClient::FetchDepotAccess(const StoredSession& stored, std::uint32_t app_id,\n'
        '',
        'CdnAuthToken CmClient::FetchCdnAuthToken(const StoredSession& stored, std::uint32_t app_id,\n'
        '                                         std::uint32_t depot_id, const std::string& host,\n'
        '                                         const std::atomic<bool>& cancel) {\n'
        '  CdnAuthToken result;\n'
        '  if (app_id == 0 || depot_id == 0 || host.empty()) return result;  // kProtocol\n'
        '  const auto deadline = Clock::now() + std::chrono::milliseconds(hooks_.deadline_ms);\n'
        '  Lease lease;\n'
        '  result.error = Acquire(stored, cancel, deadline, &lease);\n'
        '  auto& session = lease.session;\n'
        '  if (result.error == CmError::kNone) {\n'
        '    std::vector<std::uint8_t> reply;\n'
        '    result.error = session->ServiceMethod("ContentServerDirectory.GetCDNAuthToken#1",\n'
        '                                          cm::EncodeCdnAuthTokenRequest(depot_id, host, app_id), &reply);\n'
        '    // A refused method call is not a refused logon; keep kRejected for the latter.\n'
        '    if (result.error == CmError::kRejected) result.error = CmError::kProtocol;\n'
        '    if (result.error == CmError::kNone &&\n'
        '        (!cm::DecodeCdnAuthTokenResponse(reply, &result.token, &result.expires_unix) || result.token.empty()))\n'
        '      result.error = CmError::kProtocol;\n'
        '  }\n'
        '  Release(&lease, result.error);\n'
        '  return result;\n'
        '}\n'
        '\n'
        'DepotAccessResult CmClient::FetchDepotAccess(const StoredSession& stored, std::uint32_t app_id,\n'
        '',
    ),
    (
        FIX,
        'src/steam/backend/cdn_client.h',
        'void SetAuthTokenSource(',
        1,
        '  CdnError Chunk(const ContentServer& server, std::uint32_t depot_id, const std::string& sha_hex,\n'
        '                 std::size_t max_bytes, const std::atomic<bool>& cancel, std::vector<std::uint8_t>* out);\n'
        '',
        '  CdnError Chunk(const ContentServer& server, std::uint32_t depot_id, const std::string& sha_hex,\n'
        '                 std::size_t max_bytes, const std::atomic<bool>& cancel, std::vector<std::uint8_t>* out);\n'
        '\n'
        '  // Where the token for a host that refuses unauthenticated content requests comes from:\n'
        '  // (depot ID, host) -> token, empty when Steam hands out none. A cache in China answers 403 to a\n'
        '  // manifest or chunk request without one; the token then rides in the query string.\n'
        '  void SetAuthTokenSource(std::function<std::string(std::uint32_t depot_id, const std::string& host)> source) {\n'
        '    auth_source_ = source;\n'
        '  }\n'
        '  std::function<std::string(std::uint32_t depot_id, const std::string& host)> auth_token_source() const {\n'
        '    return auth_source_;\n'
        '  }\n'
        '',
    ),
    (
        FIX,
        'src/steam/backend/cdn_client.h',
        'CdnError GetAuthorized(',
        1,
        '  CdnError Get(const std::string& url, std::size_t max_bytes, std::uint32_t timeout_ms,\n'
        '               const std::atomic<bool>& cancel, std::vector<std::uint8_t>* out, bool plain_http = false,\n'
        '               bool depot_manifest = false);\n'
        '',
        '  CdnError Get(const std::string& url, std::size_t max_bytes, std::uint32_t timeout_ms,\n'
        '               const std::atomic<bool>& cancel, std::vector<std::uint8_t>* out, bool plain_http = false,\n'
        '               bool depot_manifest = false);\n'
        '  // Get, and when the host answers 401/403 and a token source is set, the same request again carrying\n'
        "  // the depot's token for that host.\n"
        '  CdnError GetAuthorized(std::uint32_t depot_id, const ContentServer& server, const std::string& tail,\n'
        '                         std::size_t max_bytes, std::uint32_t timeout_ms, const std::atomic<bool>& cancel,\n'
        '                         std::vector<std::uint8_t>* out, bool depot_manifest);\n'
        '',
    ),
    (
        FIX,
        'src/steam/backend/cdn_client.h',
        'std::function<std::string(std::uint32_t depot_id, const std::string& host)> auth_source_;',
        1,
        '  std::string ca_bundle_;\n'
        '  Perform perform_;\n'
        '  std::unique_ptr<HttpClient> http_;\n'
        '  std::string last_failure_;\n'
        '',
        '  std::string ca_bundle_;\n'
        '  Perform perform_;\n'
        '  std::unique_ptr<HttpClient> http_;\n'
        '  std::function<std::string(std::uint32_t depot_id, const std::string& host)> auth_source_;\n'
        '  int last_status_ = 0;  // the status of the last reply, 0 when the request never got one\n'
        '  std::string last_failure_;\n'
        '',
    ),
    (
        FIX,
        'src/steam/backend/cdn_client.cpp',
        'last_status_ = response.status_code;',
        1,
        '    const auto error = FromHttp(response);\n'
        '    ++stats_.requests;\n'
        '',
        '    const auto error = FromHttp(response);\n'
        '    last_status_ = response.status_code;\n'
        '    ++stats_.requests;\n'
        '',
    ),
    (
        FIX,
        'src/steam/backend/cdn_client.cpp',
        'CdnError CdnClient::GetAuthorized(',
        1,
        'CdnError CdnClient::Servers(std::uint32_t cell_id, const std::atomic<bool>& cancel,\n'
        '',
        'CdnError CdnClient::GetAuthorized(std::uint32_t depot_id, const ContentServer& server, const std::string& tail,\n'
        '                                  std::size_t max_bytes, std::uint32_t timeout_ms,\n'
        '                                  const std::atomic<bool>& cancel, std::vector<std::uint8_t>* out,\n'
        '                                  bool depot_manifest) {\n'
        '  const std::string url = Scheme(server) + server.vhost + tail;\n'
        '  const auto first = Get(url, max_bytes, timeout_ms, cancel, out, !server.https, depot_manifest);\n'
        '  if (first != CdnError::kProtocol || !auth_source_) return first;\n'
        '  if (last_status_ != 401 && last_status_ != 403) return first;\n'
        '  // A cache in China refuses content it has not been told this account may have. Steam hands out a\n'
        '  // token per depot and host for exactly that, and it travels in the query string: SteamKit sends it\n'
        '  // as the whole query, and the "t=" form is tried when that one is refused.\n'
        '  const auto token = auth_source_(depot_id, server.vhost);\n'
        '  if (token.empty()) return first;\n'
        '  const std::string variants[2] = {url + "?" + token, url + "?t=" + token};\n'
        '  // Get replaces the failure note on every attempt, so what was tried is joined here and added once.\n'
        '  std::string attempted;\n'
        '  CdnError error = CdnError::kProtocol;\n'
        '  for (int attempt = 0; attempt < 2; ++attempt) {\n'
        '    if (cancel.load(std::memory_order_acquire)) return CdnError::kCanceled;\n'
        '    error = Get(variants[attempt], max_bytes, timeout_ms, cancel, out, !server.https, depot_manifest);\n'
        '    if (error == CdnError::kNone) return error;\n'
        '    attempted += attempt == 0 ? " auth=query" : " auth=t";\n'
        '    if (last_status_ != 401 && last_status_ != 403) break;\n'
        '  }\n'
        '  last_failure_ += attempted;\n'
        '  return error;\n'
        '}\n'
        '\n'
        'CdnError CdnClient::Servers(std::uint32_t cell_id, const std::atomic<bool>& cancel,\n'
        '',
    ),
    (
        FIX,
        'src/steam/backend/cdn_client.cpp',
        'GetAuthorized(depot_id, server,',
        1,
        '  return Get(Scheme(server) + server.vhost + "/depot/" + std::to_string(depot_id) + "/manifest/" +\n'
        '                 std::to_string(gid) + "/5/" + std::to_string(request_code),\n'
        '             std::min(max_bytes, kMaxManifestDownloadBytes), kMaxHttpTimeoutMs, cancel, out, !server.https, true);\n'
        '',
        '  return GetAuthorized(depot_id, server,\n'
        '                       "/depot/" + std::to_string(depot_id) + "/manifest/" + std::to_string(gid) + "/5/" +\n'
        '                           std::to_string(request_code),\n'
        '                       std::min(max_bytes, kMaxManifestDownloadBytes), kMaxHttpTimeoutMs, cancel, out, true);\n'
        '',
    ),
    (
        FIX,
        'src/steam/backend/cdn_client.cpp',
        'GetAuthorized(depot_id, server, "/depot/" + std::to_string(depot_id) + "/chunk/" + sha_hex',
        1,
        '  return Get(Scheme(server) + server.vhost + "/depot/" + std::to_string(depot_id) + "/chunk/" + sha_hex,\n'
        "             max_bytes, 30'000, cancel, out, !server.https);\n"
        '',
        '  return GetAuthorized(depot_id, server, "/depot/" + std::to_string(depot_id) + "/chunk/" + sha_hex, max_bytes,\n'
        "                       30'000, cancel, out, false);\n"
        '',
    ),
    (
        FIX,
        'src/steam/backend/depot_installer.cpp',
        'client->SetAuthTokenSource(cdn.auth_token_source());',
        1,
        '  const auto ca_bundle = cdn.ca_bundle();\n'
        '  hooks_.make_fetcher = [ca_bundle] {\n'
        '    auto client = std::make_shared<CdnClient>(ca_bundle);\n'
        '',
        '  const auto ca_bundle = cdn.ca_bundle();\n'
        "  // A worker's own client shares the run's token source, so a chunk a Chinese cache refuses without a\n"
        '  // token is sent again with one, exactly as a manifest is.\n'
        '  hooks_.make_fetcher = [&cdn, ca_bundle] {\n'
        '    auto client = std::make_shared<CdnClient>(ca_bundle);\n'
        '    client->SetAuthTokenSource(cdn.auth_token_source());\n'
        '',
    ),
    (
        FIX,
        'src/steam/backend/steam_install_runner.cpp',
        'struct CdnAuthScope {',
        1,
        'namespace playden::steam {\n'
        '\n'
        'void LogInstallTrace(const InstallLogFn& log, std::uint32_t app, const char* marker) {',
        'namespace playden::steam {\n'
        'namespace {\n'
        '\n'
        '// Clears the CDN token source a run installs, however that run ends (every early return included).\n'
        'struct CdnAuthScope {\n'
        '  CdnClient& cdn;\n'
        '  ~CdnAuthScope() { cdn.SetAuthTokenSource({}); }\n'
        '};\n'
        '\n'
        '}  // namespace\n'
        '\n'
        'void LogInstallTrace(const InstallLogFn& log, std::uint32_t app, const char* marker) {',
    ),
    (
        FIX,
        'src/steam/backend/steam_install_runner.cpp',
        'cdn_.SetAuthTokenSource(',
        1,
        '  Result result;\n'
        '  current_app_.store(id);\n'
        '  server_name_.clear();\n'
        '  installer_.SetTuning(tuning_ ? tuning_() : DownloadTuning{});\n'
        '',
        '  Result result;\n'
        '  current_app_.store(id);\n'
        '  server_name_.clear();\n'
        '  // The content caches Steam lists in China refuse manifest and chunk requests that carry no token for\n'
        '  // their host. Ask Steam once per depot and host, through the CM session this run already uses, and\n'
        '  // keep the answers for the rest of the run.\n'
        '  std::mutex auth_mutex;\n'
        '  std::map<std::pair<std::uint32_t, std::string>, std::string> auth_tokens;\n'
        '  const auto auth_log = log_;\n'
        '  cdn_.SetAuthTokenSource([this, &session, &cancel, &auth_mutex, &auth_tokens,\n'
        '                           auth_log](std::uint32_t depot_id, const std::string& host) -> std::string {\n'
        '    std::lock_guard<std::mutex> lock(auth_mutex);\n'
        '    const auto key = std::make_pair(depot_id, host);\n'
        '    const auto known = auth_tokens.find(key);\n'
        '    if (known != auth_tokens.end()) return known->second;\n'
        '    const auto fetched = cm_.FetchCdnAuthToken(session, current_app_.load(), depot_id, host, cancel);\n'
        '    if (auth_log)\n'
        '      auth_log(current_app_.load(), "cdn_auth", fetched.ok() ? "ok" : CmErrorName(fetched.error),\n'
        '               (host + " depot=" + std::to_string(depot_id)).c_str());\n'
        '    return auth_tokens.emplace(key, fetched.token).first->second;\n'
        '  });\n'
        '  CdnAuthScope auth_scope{cdn_};\n'
        '  installer_.SetTuning(tuning_ ? tuning_() : DownloadTuning{});\n'
        '',
    ),
    # v6: the Settings page had one try and no fallback, so one slow directory answer left it empty.
    ('fix', 'src/steam/download_server_service.h',
     'virtual std::string LastFailure() const { return {}; }', 1,
     '  virtual std::string DisplayName(const std::string& id) const { return id; }\n'
        '  virtual std::string LogLabel(const std::string&) const { return "cache"; }\n',
     '  virtual std::string DisplayName(const std::string& id) const { return id; }\n'
        '  virtual std::string LogLabel(const std::string&) const { return "cache"; }\n'
        '  // Why the last List() came back empty ("http=403", "transport=timeout"), for the log.\n'
        '  virtual std::string LastFailure() const { return {}; }\n'),
    # v6: the Settings page had one try and no fallback, so one slow directory answer left it empty.
    ('fix', 'src/steam/backend/download_server_source.h',
     'std::string LastFailure() const override;', 1,
     '  std::string DisplayName(const std::string& id) const override;\n'
        '  std::string LogLabel(const std::string& id) const override;\n',
     '  std::string DisplayName(const std::string& id) const override;\n'
        '  std::string LogLabel(const std::string& id) const override;\n'
        '  std::string LastFailure() const override;\n'),
    # v6: the Settings page had one try and no fallback, so one slow directory answer left it empty.
    ('fix', 'src/steam/backend/download_server_source.cpp',
     'const char* const kBuiltinCdnHosts[] = {', 1,
     '  return host;\n'
        '}\n'
        '}\n',
     '  return host;\n'
        '}\n'
        '// Caches Steam hands out in China: the directory at api.steampowered.com answers in about eight\n'
        '// seconds from there and sometimes not at all, and these are what it lists when it does. They are\n'
        "// plain-HTTP caches that want a CDN auth token, exactly like the directory's own entries.\n"
        'const char* const kBuiltinCdnHosts[] = {\n'
        '    "gstore.val.smogfly.com", "xz.sycontroller.com", "dl.steam.clngaa.com",\n'
        '    "dl1.steam.clngaa.com",   "st.dl.eccdnx.com",   "xz.pphimalayanrt.com",\n'
        '};\n'
        '}\n'),
    # v6: the Settings page had one try and no fallback, so one slow directory answer left it empty.
    ('fix', 'src/steam/backend/download_server_source.cpp',
     'for (int attempt = 0; attempt < 2 && listed.empty(); ++attempt) {', 1,
     'bool CdnDownloadServerSource::List(const std::atomic<bool>& cancel, std::vector<DownloadServerView>* out) {\n'
        '  std::vector<ContentServer> listed;\n'
        '  if (cdn_.Servers(KnownCellId(), cancel, &listed) != CdnError::kNone || cancel) return false;\n'
        '  servers_ = std::move(listed);\n',
     'bool CdnDownloadServerSource::List(const std::atomic<bool>& cancel, std::vector<DownloadServerView>* out) {\n'
        '  std::vector<ContentServer> listed;\n'
        '  // One attempt was all the Settings page got: the directory request takes several seconds from China\n'
        '  // and gives up after 15 s, and nothing was cached, so a single slow answer left the page empty for\n'
        '  // the rest of the session. Ask twice, then offer the caches Steam has listed here before.\n'
        '  for (int attempt = 0; attempt < 2 && listed.empty(); ++attempt) {\n'
        '    if (cancel) return false;\n'
        '    if (attempt != 0) std::this_thread::sleep_for(std::chrono::milliseconds(700));\n'
        '    if (cdn_.Servers(KnownCellId(), cancel, &listed) == CdnError::kNone) break;\n'
        '  }\n'
        '  if (listed.empty()) {\n'
        '    for (const char* host : kBuiltinCdnHosts) {\n'
        '      ContentServer builtin;\n'
        '      builtin.host = host;\n'
        '      builtin.vhost = host;\n'
        '      builtin.https = false;\n'
        '      builtin.load = 50;\n'
        '      listed.push_back(std::move(builtin));\n'
        '    }\n'
        '  }\n'
        '  if (cancel) return false;\n'
        '  servers_ = std::move(listed);\n'),
    # v6: the Settings page had one try and no fallback, so one slow directory answer left it empty.
    ('fix', 'src/steam/download_server_service.cpp',
     'log(0, "server-list", failed ? "failed" : "ok", detail.c_str());', 1,
     '      if (!cancel_ && source_.List(cancel_, &listed) && !listed.empty()) state.servers = std::move(listed);\n'
        '      else { state.servers.clear(); failed = true; }\n'
        '      state.phase = failed ? DownloadServerSnapshot::Phase::kListFailed : DownloadServerSnapshot::Phase::kListed;\n',
     '      if (!cancel_ && source_.List(cancel_, &listed) && !listed.empty()) state.servers = std::move(listed);\n'
        '      else { state.servers.clear(); failed = true; }\n'
        '      state.phase = failed ? DownloadServerSnapshot::Phase::kListFailed : DownloadServerSnapshot::Phase::kListed;\n'
        '      // Listing used to be silent, so "the page is empty" could not be told apart from "never asked".\n'
        '      {\n'
        '        LogFn log;\n'
        '        {\n'
        '          std::lock_guard<std::mutex> lock(mutex_);\n'
        '          log = log_;\n'
        '        }\n'
        '        if (log) {\n'
        '          const auto detail = "n=" + std::to_string(state.servers.size()) + " " + source_.LastFailure();\n'
        '          log(0, "server-list", failed ? "failed" : "ok", detail.c_str());\n'
        '        }\n'
        '      }\n'),
    # v6: the Settings page had one try and no fallback, so one slow directory answer left it empty.
    ('fix', 'src/steam/backend/download_server_source.cpp',
     'std::string CdnDownloadServerSource::LastFailure() const', 1,
     'std::string CdnDownloadServerSource::LogLabel(const std::string& id) const { return CdnServerLabel(id); }\n',
     'std::string CdnDownloadServerSource::LogLabel(const std::string& id) const { return CdnServerLabel(id); }\n'
        'std::string CdnDownloadServerSource::LastFailure() const { return cdn_.last_failure(); }\n'),
    # v7: std::optional<std::uint32_t> cell_id;
    ('fix', 'src/steam/backend/depot_installer.h', 'std::optional<std::uint32_t> cell_id;', 1, 'struct DownloadTuning {\n  int slots = 4;\n  int ahead_files = 256;\n  std::string preferred_server;  // empty uses Steam\'s order\n  bool fastest = false;          // race the servers at download start and keep checking (preferred_server is unused)\n};\n', '// A pinned cell ("cell=N") overrides the one the logon learned: the region\'s own caches can be unusable\n// while another region\'s caches serve the same depots over HTTPS.\nstruct DownloadTuning {\n  int slots = 4;\n  int ahead_files = 256;\n  std::string preferred_server;  // empty uses Steam\'s order\n  bool fastest = false;          // race the servers at download start and keep checking (preferred_server is unused)\n  std::optional<std::uint32_t> cell_id;\n};\n'),
    # v7: seen_server = false, seen_cell = false;
    ('fix', 'src/steam/backend/depot_installer.cpp', 'seen_server = false, seen_cell = false;', 1, '  bool seen_slots = false, seen_ahead = false, seen_server = false;\n', '  bool seen_slots = false, seen_ahead = false, seen_server = false, seen_cell = false;\n'),
    # v7: key == "cell" && !seen_cell
    ('fix', 'src/steam/backend/depot_installer.cpp', 'key == "cell" && !seen_cell', 1, '    } else if (key == "ahead" && !seen_ahead && value >= 1 && value <= 65536) {\n      seen_ahead = true;\n      tuning.ahead_files = value;\n    } else return {};\n', '    } else if (key == "ahead" && !seen_ahead && value >= 1 && value <= 65536) {\n      seen_ahead = true;\n      tuning.ahead_files = value;\n    } else if (key == "cell" && !seen_cell && value >= 0 && value <= 1000000) {\n      seen_cell = true;\n      tuning.cell_id = static_cast<std::uint32_t>(value);\n    } else return {};\n'),
    # v7: tuning_.cell_id.value_or(
    ('fix', 'src/steam/backend/depot_installer.cpp', 'tuning_.cell_id.value_or(', 2, '  const auto cell_id = session.cell_id.value_or(KnownCellId());\n', '  const auto cell_id = tuning_.cell_id.value_or(session.cell_id.value_or(KnownCellId()));\n'),
    # v7: regional = std::move(*out);
    ('fix', 'src/steam/backend/depot_installer.cpp', 'regional = std::move(*out);', 1, '    // A region offered plain-HTTP caches only (China) can list caches whose bytes never arrive; the worldwide\n    // list follows them, so an install there still moves instead of stopping at zero. The region\'s own order\n    // stays first, and the fastest race still decides which server serves a download.\n    const bool plain_only = listed == CdnError::kNone &&\n        std::none_of(out->begin(), out->end(), [](const ContentServer& server) { return server.https; });\n    if (cell != 0 && plain_only && !cancel.load(std::memory_order_acquire)) {\n      std::vector<ContentServer> worldwide;\n      if (cdn.Servers(0, cancel, &worldwide) == CdnError::kNone)\n        for (auto& server : worldwide)\n          if (std::none_of(out->begin(), out->end(),\n                           [&server](const ContentServer& kept) { return kept.vhost == server.vhost; }))\n            out->push_back(std::move(server));\n    }\n    return listed;\n', '    // A region offered plain-HTTP caches only (China) refuses those caches even when a CDN auth token was\n    // presented (http=403 / http=500 in install.log), and asking for cell 0 from that network returns the same\n    // three entries. Other cells do list the overseas SteamPipe caches, which serve over HTTPS and need no\n    // token, so those are put first and the region\'s own order is kept as the last resort.\n    const bool plain_only = listed == CdnError::kNone && out &&\n        std::none_of(out->begin(), out->end(), [](const ContentServer& server) { return server.https; });\n    if (plain_only && cell != 1 && !cancel.load(std::memory_order_acquire)) {\n      std::vector<ContentServer> regional = std::move(*out);\n      for (const std::uint32_t alternative : {1u, 2u, 3u}) {\n        if (cancel.load(std::memory_order_acquire)) return CdnError::kCanceled;\n        std::vector<ContentServer> wide;\n        if (cdn.Servers(alternative, cancel, &wide) != CdnError::kNone) continue;\n        for (auto& server : wide) {\n          if (!server.https) continue;\n          const bool known = std::any_of(out->begin(), out->end(),\n                                        [&server](const ContentServer& kept) { return kept.vhost == server.vhost; });\n          if (!known) out->push_back(std::move(server));\n        }\n        if (!out->empty()) break;\n      }\n      for (auto& server : regional) out->push_back(std::move(server));\n    }\n    return listed;\n'),
    # v7: regional = std::move(listed);
    ('fix', 'src/steam/backend/download_server_source.cpp', 'regional = std::move(listed);', 1, '  if (listed.empty()) {\n    for (const char* host : kBuiltinCdnHosts) {\n', '  // The region\'s own caches answer 403/500 to manifest requests; other cells list overseas SteamPipe caches\n  // that are reachable over HTTPS and need no token, so show those instead when they answer.\n  const bool plain_only = !listed.empty() &&\n      std::none_of(listed.begin(), listed.end(), [](const ContentServer& server) { return server.https; });\n  if (plain_only) {\n    std::vector<ContentServer> regional = std::move(listed);\n    for (const std::uint32_t alternative : {1u, 2u, 3u}) {\n      if (cancel) return false;\n      std::vector<ContentServer> wide;\n      if (cdn_.Servers(alternative, cancel, &wide) != CdnError::kNone) continue;\n      for (auto& server : wide) {\n        if (!server.https) continue;\n        const bool known = std::any_of(listed.begin(), listed.end(),\n                                      [&server](const ContentServer& kept) { return kept.vhost == server.vhost; });\n        if (!known) listed.push_back(std::move(server));\n      }\n      if (!listed.empty()) break;\n    }\n    for (auto& server : regional) listed.push_back(std::move(server));\n  }\n  if (listed.empty()) {\n    for (const char* host : kBuiltinCdnHosts) {\n'),

    # --- throughput: several servers, more slots -----------------------------------------------
    (
        FIX,
        'src/steam/backend/depot_installer.h',
        'int spread = 0;',
        1,
        '  int slots = 4;\n  int ahead_files = 256;\n',
        '  int slots = 4;\n  int spread = 0;                // 0 keeps every worker on `primary`; N starts them on N servers\n  int ahead_files = 256;\n',
    ),
    (
        FIX,
        'src/steam/backend/depot_installer.h',
        'valid slot counts are clamped to 1..16',
        1,
        '// A missing or malformed file uses defaults; valid slot counts are clamped to 1..8. "server=fastest"\n',
        '// A missing or malformed file uses defaults; valid slot counts are clamped to 1..16. "server=fastest"\n',
    ),
    (
        FIX,
        'src/steam/backend/depot_installer.cpp',
        '  bool seen_spread = false;',
        1,
        '  bool seen_slots = false, seen_ahead = false, seen_server = false, seen_cell = false;\n',
        '  bool seen_slots = false, seen_ahead = false, seen_server = false, seen_cell = false;\n  bool seen_spread = false;\n',
    ),
    (
        FIX,
        'src/steam/backend/depot_installer.cpp',
        'tuning.slots = std::clamp(value, 1, 16);',
        1,
        '      tuning.slots = std::clamp(value, 1, 8);\n',
        '      tuning.slots = std::clamp(value, 1, 16);\n',
    ),
    (
        FIX,
        'src/steam/backend/depot_installer.cpp',
        'key == "spread" && !seen_spread',
        1,
        '    } else if (key == "ahead" && !seen_ahead && value >= 1 && value <= 65536) {\n',
        '    } else if (key == "spread" && !seen_spread && value >= 0 && value <= 32) {\n      seen_spread = true;\n      tuning.spread = value;\n    } else if (key == "ahead" && !seen_ahead && value >= 1 && value <= 65536) {\n',
    ),
    (
        FIX,
        'src/steam/backend/depot_installer.cpp',
        'const int slots = std::clamp(tuning_.slots, 1, 16);',
        1,
        '  const int slots = std::clamp(tuning_.slots, 1, 8);\n',
        '  const int slots = std::clamp(tuning_.slots, 1, 16);\n',
    ),
    (
        FIX,
        'src/steam/backend/depot_installer.cpp',
        'const std::size_t spread = server_count < 2',
        1,
        '  const std::size_t server_count = servers.size();\n',
        "  const std::size_t server_count = servers.size();\n  // One throttled stream per connection is the usual limit on this side of a long route, so give the\n  // workers different starting servers instead of queueing every chunk behind `primary`. A worker that\n  // fails over still walks the list from its own base, and `primary` stays worker 0's server.\n  const std::size_t spread = server_count < 2\n      ? 1\n      : std::min<std::size_t>(static_cast<std::size_t>(std::clamp(tuning_.spread, 1, 32)), server_count);\n",
    ),
    (
        FIX,
        'src/steam/backend/depot_installer.cpp',
        '("spread=" + std::to_string(spread)).c_str()',
        1,
        '  const std::size_t spread = server_count < 2\n      ? 1\n      : std::min<std::size_t>(static_cast<std::size_t>(std::clamp(tuning_.spread, 1, 32)), server_count);\n',
        '  const std::size_t spread = server_count < 2\n      ? 1\n      : std::min<std::size_t>(static_cast<std::size_t>(std::clamp(tuning_.spread, 1, 32)), server_count);\n  trace(("spread=" + std::to_string(spread)).c_str());\n',
    ),
    (
        FIX,
        'src/steam/backend/depot_installer.cpp',
        'spread > 1) base = (primary + slot % spread) % server_count;',
        1,
        '          if (!probe_chunk && base != last_base) {\n',
        '          if (!probe_chunk && spread > 1) base = (primary + slot % spread) % server_count;\n          if (!probe_chunk && base != last_base) {\n',
    ),
    (
        FIX,
        'src/homebrew/host.cpp',
        'tuning.spread = 12;',
        1,
        '            if (download_tuning_state.downloads_slow_network.load()) tuning.slots = 8;\n',
        '            if (download_tuning_state.downloads_slow_network.load()) {\n              tuning.slots = 12;\n              tuning.spread = 12;\n            }\n',
    ),
]


def read(path):
    with open(path, encoding="utf-8", newline="") as handle:
        return handle.read()


def write(path, text):
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--allow-plain-http", action="store_true",
                        help="also keep plain-HTTP content servers listed after the HTTPS ones")
    parser.add_argument("--revert", action="store_true", help="undo the fix")
    parser.add_argument("--repo", default=".", help="repository root (default: the current directory)")
    args = parser.parse_args()

    levels = {FIX, FIX_PLAIN} if args.allow_plain_http else {FIX}
    root = pathlib.Path(args.repo)
    if not (root / "src/steam/backend/cm_client.cpp").is_file():
        print("error: %s is not a Playden checkout (src/steam/backend/cm_client.cpp is missing)"
              % root.resolve(), file=sys.stderr)
        return 2
    missing = sorted({name for level, name, _marker, _count, _old, _new in EDITS
                      if level in levels and not (root / name).is_file()})
    if missing:
        print("error: %s is missing the file(s) this patch edits:\n  %s"
              % (root.resolve(), "\n  ".join(missing)), file=sys.stderr)
        return 2

    # Plan every edit before writing anything, so a mismatch leaves the tree as it was.
    planned = {}
    problems = []
    applied = 0
    # Edits are undone newest first: one edit's text can sit inside another's, so only that order
    # restores the original sources exactly.
    for level, name, marker, count, old, new in (reversed(EDITS) if args.revert else EDITS):
        if level not in levels:
            continue
        path = root / name
        text = planned.get(path)
        if text is None:
            text = read(path)
        # The marker only the patched sources carry, since an edit's old text can be a prefix of its new
        # text (a declaration that gains a comment and a function after it, say).
        patched = marker in text
        if patched != args.revert:
            print("skip  %s: already %s" % (name, "patched" if patched else "reverted"))
            continue
        source, target = (new, old) if args.revert else (old, new)
        found = text.count(source)
        if found != count:
            problems.append("%s: found %d of the %d expected place(s):\n%s"
                            % (name, found, count, source))
            continue
        planned[path] = text.replace(source, target)
        applied += 1

    if problems:
        print("error: the sources do not match this patch -- nothing was written:", file=sys.stderr)
        for problem in problems:
            print("\n--- " + problem, file=sys.stderr)
        return 1

    for path, text in planned.items():
        write(path, text)
        print("write %s" % path.relative_to(root))

    if not applied:
        print("nothing to do: the sources are already in the state this patch asks for")
        return 0
    print("%s %d edit(s) in %d file(s)" % ("reverted" if args.revert else "applied", applied, len(planned)))
    if not args.revert:
        print("next: scripts/fetch-deps.sh, scripts/build-lapy-helper.sh, scripts/build-homebrew-ps5.sh")
    return 0


if __name__ == "__main__":
    sys.exit(main())
