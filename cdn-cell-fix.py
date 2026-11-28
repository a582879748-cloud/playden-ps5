#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Make Playden ask Steam for *this network's* content servers, and follow the hop they answer with.

Two separate faults keep a download from finishing on a console in China, and this script fixes both.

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
   zero bytes (install.log: "manifest unavailable http=302"). The fix follows that hop, but only for
   requests that already opted into plain HTTP and only to http/https: the HTTPS path stays redirect-free.

Run it from the repository root (or pass --repo):

    python3 cdn-cell-fix.py                     # the fix: 8 edits over 5 files (9 replacements)
    python3 cdn-cell-fix.py --allow-plain-http  # + keep plain-HTTP caches listed: 2 more edits
    python3 cdn-cell-fix.py --revert            # undo the fix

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
    # --- the 302 hop: a plain-HTTP cache names the cache that actually serves the bytes -----------
    (
        FIX,
        "src/steam/backend/http_client.cpp",
        "CURLOPT_FOLLOWLOCATION, request.allow_plain_http ? 1L : 0L",
        1,
        '    PLAYDEN_SETOPT(CURLOPT_FOLLOWLOCATION, 0L);\n'
        '    PLAYDEN_SETOPT(CURLOPT_MAXREDIRS, 0L);\n'
        '    PLAYDEN_SETOPT(CURLOPT_PROTOCOLS_STR, request.allow_plain_http ? "http,https" : "https");\n'
        '    PLAYDEN_SETOPT(CURLOPT_REDIR_PROTOCOLS_STR, "https");\n',
        "    // A region whose caches are plain-HTTP only (China) does not serve depot bytes itself: it answers\n"
        "    // 302 with the signed URL of the cache that does, and the official client follows that hop (its\n"
        "    // content log calls it \"CChunkRequestRedirectHandler\"). Requests that opted into plain HTTP follow\n"
        "    // it too, still only to http/https and a few hops deep; the HTTPS path stays redirect-free, which is\n"
        "    // all the overseas caches ever needed.\n"
        '    PLAYDEN_SETOPT(CURLOPT_FOLLOWLOCATION, request.allow_plain_http ? 1L : 0L);\n'
        '    PLAYDEN_SETOPT(CURLOPT_MAXREDIRS, request.allow_plain_http ? 3L : 0L);\n'
        '    PLAYDEN_SETOPT(CURLOPT_PROTOCOLS_STR, request.allow_plain_http ? "http,https" : "https");\n'
        '    PLAYDEN_SETOPT(CURLOPT_REDIR_PROTOCOLS_STR, request.allow_plain_http ? "http,https" : "https");\n',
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
    for level, name, marker, count, old, new in EDITS:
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
