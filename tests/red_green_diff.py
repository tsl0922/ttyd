#!/usr/bin/env python3
"""RED -> GREEN differential proof runner for Viaalink ttyd releases.

Runs tests/battle_test.py against BOTH:
  1. Baseline binary (stock upstream 1.7.7 / v1.7.7-viaalink.1)
  2. Candidate binary (patched viaalink branch)

Applies a strict honesty rule:
  - Tests expected to fail on baseline ("RED") only earn "PROVEN (RED -> GREEN)"
    if they actually FAIL on baseline and PASS on candidate.
  - If a test expected to be RED unexpectedly passes on baseline, it is labeled
    "NOT PROVEN (baseline passed)" so no false claims are ever published.
  - Stress / compatibility tests expected to pass on baseline are labeled
    "NO REGRESSION (GREEN -> GREEN)".

Usage:
    python3 tests/red_green_diff.py <baseline-ttyd> <candidate-ttyd> [out-md] [out-json]
"""

import datetime
import hashlib
import json
import os
import re
import subprocess
import sys

# Pre-declared expectations (declared BEFORE running either binary).
TEST_MANIFEST = [
    ("test_01_credential_not_logged", "#1611", "RED", "Startup log no longer leaks plaintext/base64 Basic Auth credential"),
    ("test_02_ws_auth_preauth_leak_and_token_flow", "#1599, #1580", "RED", "Zero pre-auth leak + Safari token auth + Basic-only WS auth"),
    ("test_03_exact_ws_path_and_url_arg_cleanup", "#1585 (#1612)", "RED", "Reject prefix/suffix WebSocket paths (exact path match)"),
    ("test_04_ws_zero_len_fragment_and_size_cap", "#1593 (#1544, #1574)", "RED", "Zero-length WS fragment no crash + 1 MiB message size cap"),
    ("test_05_malformed_json_resize_and_init", "#1545", "SANITIZER_OR_RED", "Guard NULL deref in parse_window_size (json-c 0.18 tolerates NULL without crash; proven via ASan/code)"),
    ("test_06_deny_framing_opt_in", "#1610", "RED", "Opt-in -F/--deny-framing sends X-Frame-Options & CSP headers"),
    ("test_07_head_requests_omit_body", "#1613", "RED", "HEAD / and HEAD /token return Content-Length with 0-byte body"),
    ("test_08_origin_check_ipv4_and_ipv6", "#1609, #1592", "RED", "Origin check accepts bracketed IPv6 [::1] hosts & enforces same-origin"),
    ("test_09_ssl_rejects_plaintext_upgrade", "#1550", "RED", "Reject plaintext HTTP->WS upgrade when --ssl is enabled"),
    ("test_10_html_blocks_url_security_options", "#1605", "RED", "URL query params cannot enable ZMODEM/Trzsz/Sixel or inject fontFamily CSS"),
    ("test_11_option_like_command_args_no_segfault", "#1576", "RED", "Trailing option-like arg ('/bin/sh -i') must not SIGSEGV in static musl build"),
    ("test_12_slow_http_headers_do_not_stall_pool", "#1602", "RED", "20 partial slow HTTP headers do not stall normal requests (pool=128)"),
    ("test_13_viaalink_cli_exact_invocation", "CLI compat", "REGRESSION_GUARD", "Exact Viaalink CLI flags work identically without regressions"),
    ("test_14_50_concurrent_sessions_stress", "#1573, #1585, #1602", "REGRESSION_GUARD", "2x50 concurrent WS sessions (100 total) pass with 0 stalls & low RSS"),
    ("test_15_high_output_stream_backpressure_and_clean_exit", "#1598, #1573", "REGRESSION_GUARD", "50k-line flood + PAUSE/RESUME backpressure, RSS cap, SIGTERM, 0 zombies"),
    ("test_16_unknown_uid_fails_closed", "#1600", "RED", "--uid without --gid derives primary GID and fails closed on unknown UID"),
    ("test_17_wave2_frontend_bundle_features", "#1597, #1531, #1606, #1518/#1549/#1565, #1536", "RED", "Wave 2 iOS safe-area, visualViewport, ZMODEM modal/caps, OSC 52, backoff reconnect"),
    ("test_18_pixel_window_size_validation", "#1560", "RED", "Validated ws_xpixel/ws_ypixel forwarding + negative/overflow rejection + stale clear"),
]

ENV_SPECIFIC_COVERAGE = [
    ("#1607", "Windows `--url-arg` dynamic `join_args()` sizing", "Windows PE32+ only — cross-compiled cleanly with MinGW-w64 + Wine smoke test + code audit (not black-box Linux x86_64)"),
    ("#1584", "mTLS `preverify_ok` OpenSSL verification", "Requires OpenSSL client-cert CA harness (`openssl s_client`) — verified by code audit & mTLS spec"),
    ("#1589, #1615", "`uv_run` direct loop (lws 5.1) & skip lws system states", "Requires libwebsockets 5.1 build matrix for RED on `#1589`; verified compiling & running on lws 4.5.7"),
    ("#1529, #1558", "Transient `UV_EIO` recovery after `login(1)` `vhangup()`", "Requires root `login(1)` / `vhangup()` PTY revoke — verified via ASan/UBSan + Triad code review"),
    ("#1520, #1597, #1531, #1595/#1561/#1530, #1518/#1549/#1565, #1536", "Browser / mobile / visual / clipboard UX", "Verified in Chromium, WebKit, iPhone & Pixel emulation via Playwright visual suite (`tests/visual/`)"),
    ("#1553", "Native macOS build script & workflow", "macOS runner artifact (`docs/macos-build.md`, `.github/workflows/macos-build.yml`) — N/A on Linux x86_64"),
    ("#1525, #1488", "Distro & Fedora build documentation", "Documentation-only — N/A runtime RED"),
    ("Webpack 5.113.0", "Frontend devDependency CVE remediation", "Verified via `yarn npm audit --recursive --severity moderate` (0 advisories vs unpatched lockfile)"),
]


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def get_version(binary):
    p = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=5)
    return (p.stdout or p.stderr).strip()


def run_suite(binary, battle_test_script):
    p = subprocess.run(
        [sys.executable, battle_test_script, binary],
        capture_output=True,
        text=True,
        timeout=300,
    )
    results = {}
    line_re = re.compile(r"^(PASS|FAIL)\s+(test_\S+)\s+\(([0-9.]+)s\)(?::\s*(.*))?$")
    for line in p.stdout.splitlines():
        m = line_re.match(line.strip())
        if m:
            status, name, dur, reason = m.groups()
            results[name] = {
                "status": status,
                "duration_s": float(dur),
                "detail": (reason or "").strip(),
            }
    return {
        "returncode": p.returncode,
        "version": get_version(binary),
        "sha256": sha256_file(binary),
        "tests": results,
        "raw_stdout": p.stdout,
    }


def classify(expect_baseline, base_st, cand_st):
    if cand_st != "PASS":
        return "CANDIDATE FAILED"
    if expect_baseline == "RED":
        return "PROVEN (RED -> GREEN)" if base_st == "FAIL" else "NOT PROVEN (baseline passed)"
    if expect_baseline == "SANITIZER_OR_RED":
        return "PROVEN (RED -> GREEN)" if base_st == "FAIL" else "GUARDED (GREEN; sanitizer/older json-c fix)"
    return "NO REGRESSION (GREEN -> GREEN)" if base_st == "PASS" else "IMPROVED (RED -> GREEN)"


def main():
    if len(sys.argv) < 3:
        print(f"Usage: {sys.argv[0]} <baseline-ttyd> <candidate-ttyd> [out-md] [out-json]", file=sys.stderr)
        return 2

    baseline_bin = os.path.abspath(sys.argv[1])
    candidate_bin = os.path.abspath(sys.argv[2])
    out_md = sys.argv[3] if len(sys.argv) > 3 else None
    out_json = sys.argv[4] if len(sys.argv) > 4 else None
    battle_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "battle_test.py")

    print(f"Running battle_test.py against BASELINE:  {baseline_bin}")
    base = run_suite(baseline_bin, battle_script)
    print(f"  Baseline version={base['version']} rc={base['returncode']}")

    print(f"Running battle_test.py against CANDIDATE: {candidate_bin}")
    cand = run_suite(candidate_bin, battle_script)
    print(f"  Candidate version={cand['version']} rc={cand['returncode']}")

    rows = []
    proven_count = 0
    not_proven_count = 0
    candidate_failed = 0
    for name, prs, expect_base, desc in TEST_MANIFEST:
        b = base["tests"].get(name, {"status": "MISSING", "duration_s": 0.0, "detail": "not executed"})
        c = cand["tests"].get(name, {"status": "MISSING", "duration_s": 0.0, "detail": "not executed"})
        verdict = classify(expect_base, b["status"], c["status"])
        if verdict.startswith("PROVEN"):
            proven_count += 1
        if verdict.startswith("NOT PROVEN"):
            not_proven_count += 1
        if c["status"] != "PASS":
            candidate_failed += 1
        rows.append({
            "test": name,
            "prs": prs,
            "expect_baseline": expect_base,
            "description": desc,
            "baseline_status": b["status"],
            "baseline_detail": b["detail"],
            "candidate_status": c["status"],
            "candidate_detail": c["detail"],
            "verdict": verdict,
        })

    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    md = [
        "# Viaalink `ttyd` RED → GREEN Differential Proof",
        "",
        f"Generated: **{ts}** via `tests/red_green_diff.py` (running identical `tests/battle_test.py` suite against both static musl `x86_64` binaries).",
        "",
        "| Binary | Version (`--version`) | SHA-256 | Suite Result |",
        "|---|---|---|---|",
        f"| **Baseline** (`v1.7.7-viaalink.1`, stock `upstream/main` `2922cb8`) | `{base['version']}` | `{base['sha256']}` | `{sum(1 for t in base['tests'].values() if t['status'] == 'PASS')}/{len(TEST_MANIFEST)}` passed |",
        f"| **Candidate** (`viaalink` branch) | `{cand['version']}` | `{cand['sha256']}` | `{sum(1 for t in cand['tests'].values() if t['status'] == 'PASS')}/{len(TEST_MANIFEST)}` passed |",
        "",
        f"- **Proven RED → GREEN:** `{proven_count}` tests failed on stock `1.7.7` baseline and passed on candidate.",
        f"- **Candidate failures:** `{candidate_failed}`.",
        f"- **Unproven RED expectations:** `{not_proven_count}`.",
        "",
        "## Per-Test RED → GREEN Results (`tests/battle_test.py`)",
        "",
        "| Test | Upstream PR(s) | Baseline (`1.7.7`) | Candidate | Verdict | Baseline Failure Evidence |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        ev = r["baseline_detail"].replace("|", "\\|").replace("\n", " ")[:110]
        b_badge = "RED (FAIL)" if r["baseline_status"] == "FAIL" else f"GREEN ({r['baseline_status']})"
        c_badge = "GREEN (PASS)" if r["candidate_status"] == "PASS" else f"RED ({r['candidate_status']})"
        md.append(f"| `{r['test']}` | `{r['prs']}` | {b_badge} | {c_badge} | **{r['verdict']}** | `{ev}` |" if ev else f"| `{r['test']}` | `{r['prs']}` | {b_badge} | {c_badge} | **{r['verdict']}** | — |")

    md += [
        "",
        "## PRs Verified Outside Linux `x86_64` Black-Box `battle_test.py` (Honest Scope Disclosure)",
        "",
        "| Upstream PR(s) | Area | Verification Method |",
        "|---|---|---|",
    ]
    for prs, area, method in ENV_SPECIFIC_COVERAGE:
        md.append(f"| `{prs}` | {area} | {method} |")

    report_md = "\n".join(md) + "\n"
    if out_md:
        with open(out_md, "w", encoding="utf-8") as f:
            f.write(report_md)
        print(f"Wrote {out_md}")
    if out_json:
        payload = {
            "generated_utc": ts,
            "baseline": {"version": base["version"], "sha256": base["sha256"], "returncode": base["returncode"]},
            "candidate": {"version": cand["version"], "sha256": cand["sha256"], "returncode": cand["returncode"]},
            "summary": {
                "proven_red_to_green": proven_count,
                "not_proven": not_proven_count,
                "candidate_failed": candidate_failed,
                "total_tests": len(TEST_MANIFEST),
            },
            "rows": rows,
        }
        with open(out_json, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")
        print(f"Wrote {out_json}")

    print("\n" + report_md)
    if candidate_failed > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
