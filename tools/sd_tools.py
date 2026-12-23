#!/usr/bin/env python3
"""
sd_tools.py - Zero-risk SD-card helper for the SUVCON (JieLi DV17 / AC57xx) dash cam.

Supported firmware SD-card features (decoded from sdram_04000000.bin):
  1. Debug logger: creating LOG/SD_PRINTF.BIN enables firmware event logging
     to LOG/LOG****.TXT (func 0x04007b08).
  2. Hidden plain-text config engine: config.bin at SD root (func 0x04014204):
     - Unix LF ('\\n') line endings required (CR is not stripped).
     - Line 0 must be a header line without ':' or ';' (e.g. '[config]').
     - Subsequent lines: '<key>:<value>;'
     - Ends with '@' sentinel.
     - Supported keys: 'time' ('YYYY/MM/DD HH:MM:SS'), plus all 42 db_cfg keys
       (kvo, cyc, wdr, mic, dat, pro, aff, fre, lag, res, ires, two, gra, par,
       mot, exp, gap, gaplen, etc.).
     - NOTE: Firmware does NOT delete config.bin after reading it, so remove
       config.bin once applied (especially when using 'time:').

Usage:
  python3 sd_tools.py setup --mount /run/media/... [--time-offset 30] [--set kvo=0] [--no-time]
  python3 sd_tools.py clean-config --mount /run/media/...
  python3 sd_tools.py inspect --mount /run/media/...
"""
import argparse
import datetime
import glob
import os
import sys

VALID_DB_KEYS = {
    "mic", "mot", "par", "wdr", "num", "dat", "two", "gra", "res", "cyc",
    "exp", "gap", "gaplen", "cna", "cnb", "cnc", "cn1", "kvo", "lag", "fre",
    "aff", "pro", "tvm", "lan", "hlw", "rled", "bkl", "sok", "pdat", "cyt",
    "qua", "acu", "phm", "pres", "wbl", "col", "sca", "pexp", "iso", "ver",
    "dac", "ires",
}
SPECIAL_KEYS = {"time", "version", "version1"}
DANGEROUS_KEYS = {"dvdd18", "DVDD18", "avdd28", "key", "key_set", "key_remap", "index"}


def build_config_bin(set_time: datetime.datetime | None, settings: dict[str, str]) -> bytes:
    """Build config.bin matching the exact 4-bracket parser in func 0x04014204:
      - Line 0: header without ':' or ';' (sets newline_pos[0])
      - Before bracket_pos[0]: special keys ('time', 'version', 'version1')
      - [s0], [s1], [s2], [end]: 4 '[' markers required because 0x040143d4 exits
        immediately if semi_pos[i] >= bracket_pos[3]!
      - Lines whose preceding semi_pos[i] falls between bracket_pos[0..3] are
        routed to db_cfg (app_check_config -> db_update + db_flush).
      - Ends with '@' sentinel.
    """
    lines = ["// suvcon config"]  # Line 0: sets newline_pos[0], no ':' or ';'
    if set_time is not None:
        lines.append(f"time:{set_time.strftime('%Y/%m/%d %H:%M:%S')};")
    for k, v in settings.items():
        if k in SPECIAL_KEYS:
            if ":" in v or ";" in v or "\n" in v or "\r" in v or "@" in v:
                raise ValueError(f"Invalid delimiter character in value for {k!r}: {v!r}")
            lines.append(f"{k}:{v};")

    lines.append("[video]")  # bracket_pos[0]
    db_items = [(k, v) for k, v in settings.items() if k not in SPECIAL_KEYS]
    if db_items:
        # Put a harmless dummy key:val; pair so the next entry's semi_pos[r4] >= bracket_pos[0]
        lines.append("noop:0;")
        for k, v in db_items:
            if k in DANGEROUS_KEYS:
                raise ValueError(f"Refusing to write hardware/key-remap key {k!r}")
            if k not in VALID_DB_KEYS:
                raise ValueError(f"Unknown config.bin key {k!r}")
            if ":" in v or ";" in v or "\n" in v or "\r" in v or "@" in v:
                raise ValueError(f"Invalid delimiter character in value for {k!r}: {v!r}")
            lines.append(f"{k}:{v};")

    lines.append("[photo]")  # bracket_pos[1]
    lines.append("[sys]")    # bracket_pos[2]
    lines.append("[end]")    # bracket_pos[3] (must be > all semi_pos!)
    lines.append("@")
    return ("\n".join(lines) + "\n").encode("ascii")


def cmd_setup(a):
    mnt = a.mount
    if not os.path.isdir(mnt):
        sys.exit(f"Mount point not found: {mnt}")

    # 1. Enable SD_PRINTF logger
    log_dir = os.path.join(mnt, "LOG")
    os.makedirs(log_dir, exist_ok=True)
    trig = os.path.join(log_dir, "SD_PRINTF.BIN")
    with open(trig, "wb") as f:
        f.write(b"1\n")
    print(f"Created logger trigger: {trig}")

    # 2. Write config.bin if time or settings requested
    settings = {}
    for item in a.set or []:
        if "=" not in item:
            sys.exit(f"--set expects KEY=VALUE, got {item!r}")
        k, v = item.split("=", 1)
        settings[k.strip()] = v.strip()

    dt = None
    if not a.no_time:
        dt = datetime.datetime.now() + datetime.timedelta(seconds=a.time_offset)

    if dt is not None or settings:
        cfg_bytes = build_config_bin(dt, settings)
        cfg_path = os.path.join(mnt, "config.bin")
        with open(cfg_path, "wb") as f:
            f.write(cfg_bytes)
        print(f"Wrote {cfg_path} ({len(cfg_bytes)} bytes):")
        print(cfg_bytes.decode("ascii").rstrip())


def cmd_clean_config(a):
    cfg_path = os.path.join(a.mount, "config.bin")
    if os.path.exists(cfg_path):
        os.remove(cfg_path)
        print(f"Removed {cfg_path}")
    else:
        print(f"No config.bin present at {cfg_path}")


def cmd_inspect(a):
    mnt = a.mount
    print(f"=== Root of {mnt} ===")
    for name in sorted(os.listdir(mnt)):
        p = os.path.join(mnt, name)
        st = os.stat(p)
        kind = "DIR " if os.path.isdir(p) else f"{st.st_size:>10d}B"
        print(f"  {kind}  {name}")

    log_dir = os.path.join(mnt, "LOG")
    if os.path.isdir(log_dir):
        print(f"\n=== {log_dir} ===")
        for p in sorted(glob.glob(os.path.join(log_dir, "*"))):
            sz = os.path.getsize(p)
            print(f"  {os.path.basename(p):20s}  {sz} bytes")
            if p.upper().endswith(".TXT") and sz > 0:
                data = open(p, "rb").read(8192).decode("latin-1", errors="replace")
                print("--- content ---")
                print(data.rstrip())
                print("---------------")

    for sub in ("DCIM/1", "DCIM/2"):
        d = os.path.join(mnt, sub)
        if os.path.isdir(d):
            files = sorted(os.listdir(d))
            print(f"\n=== {sub} ({len(files)} files, newest 5) ===")
            for fn in files[-5:]:
                p = os.path.join(d, fn)
                st = os.stat(p)
                mt = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                print(f"  {fn:28s}  {st.st_size:>10d}B  mtime={mt}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("setup", help="Write LOG/SD_PRINTF.BIN and config.bin")
    p.add_argument("--mount", required=True)
    p.add_argument("--time-offset", type=int, default=45, help="Seconds ahead of now for unplug/boot")
    p.add_argument("--no-time", action="store_true", help="Do not include time: in config.bin")
    p.add_argument("--set", action="append", help="Extra db_cfg key=value (e.g. --set kvo=0)")

    p = sub.add_parser("clean-config", help="Remove config.bin from SD root")
    p.add_argument("--mount", required=True)

    p = sub.add_parser("inspect", help="Inspect LOG/ files and newest clips")
    p.add_argument("--mount", required=True)

    a = ap.parse_args()
    {"setup": cmd_setup, "clean-config": cmd_clean_config, "inspect": cmd_inspect}[a.cmd](a)


if __name__ == "__main__":
    main()
