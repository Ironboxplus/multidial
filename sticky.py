"""Read side of mwan3 sticky + the validation for editing it (/api/sticky,
/api/traffic).

Pure functions over command output text: the daemon runs `ipset list`,
`iptables -t mangle -S`, `dnsmasq --version` and the sysfs reads through its
injected Runner and hands the text here. Tests feed anonymized fixture output
(tests/fixtures/sticky).

mwan3 marks a flow with the interface id shifted into mmx_mask (default
0x3f00). The id is the 1-based position of the interface among the `interface`
sections of /etc/config/mwan3 -- /lib/mwan3/mwan3.sh `mwan3_update_iface_to_table`
numbers them in `config_foreach ... interface` order and `mwan3_get_iface_id`
looks the number up; /lib/mwan3/common.sh `mwan3_id2mask` spreads the id's bits
over the mask's set bits (so id 1 -> 0x100, id 5 -> 0x500 with 0x3f00).
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from . import sqm
from .config import BALANCE_MODES, Globals, normalize_cidr

MMX_MASK = 0x3F00
TIMEOUT_CHOICES = (300, 600, 1800, 3600)
POLICY_NAME = "md_balanced"
UNSUPPORTED_DOMAINS_MSG = "dnsmasq 未编译 ipset，暂不支持域名"

MANGLE_CMD = "iptables -t mangle -S"
DNSMASQ_CMD = "dnsmasq --version 2>&1"

_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")
_DEVICE_RE = re.compile(r"^dial[0-9]+$")
_DOMAIN_RE = re.compile(r"^(?=.{3,253}$)([a-z0-9-]+\.)+[a-z]{2,}$", re.I)  # = proto isDomain
_MEMBER_RE = re.compile(
    r"^(\d+\.\d+\.\d+\.\d+),(0x[0-9a-fA-F]+)(?:\s+timeout\s+(\d+))?")
_COMMENT_RE = re.compile(r'--comment "(\S+) \d+ \d+"')
_XMARK_RE = re.compile(r"--set-xmark (0x[0-9a-fA-F]+)/(0x[0-9a-fA-F]+)")
_STAT_RANDOM_RE = re.compile(r" -m statistic --mode random --probability [0-9.]+")
_STAT_NTH_RE = re.compile(r" -m statistic --mode nth --every (\d+)(?: --packet (\d+))?")


def _natural(dev: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", dev)]


def ipset_cmd(rule: str) -> str:
    return f"ipset list mwan3_rule_ipv4_{rule} 2>/dev/null"


def traffic_cmd(devices: List[str]) -> str:
    """One line per dial: `<dial> <ifb4dial tx_bytes> <dial tx_bytes>` (`-` = unreadable).

    The ingress IFB's tx is what was delivered to the LAN side (download); the
    dial's own tx is what left toward the campus (upload)."""
    parts = []
    for dev in devices:
        if not _DEVICE_RE.match(dev):
            continue
        rd = lambda d: (f"$(cat /sys/class/net/{d}/statistics/tx_bytes "
                        "2>/dev/null || echo -)")
        parts.append(f'echo "{dev} {rd(sqm.ifb_name(dev))} {rd(dev)}"')
    return "; ".join(parts) or ":"


def parse_traffic(text: str) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    for raw in (text or "").splitlines():
        tok = raw.split()
        if len(tok) != 3 or not _DEVICE_RE.match(tok[0]):
            continue
        entry = {}
        if tok[1].isdigit():
            entry["down_bytes"] = int(tok[1])
        if tok[2].isdigit():
            entry["up_bytes"] = int(tok[2])
        if entry:
            out[tok[0]] = entry
    return out


# --- mwan3 config / mark mapping ------------------------------------------
def _uci_sections(uci_text: str) -> List[Tuple[str, str, Dict[str, str]]]:
    """(name, type, options) per `mwan3.<sec>` of `uci show mwan3`, in file order."""
    order: List[str] = []
    types: Dict[str, str] = {}
    opts: Dict[str, Dict[str, str]] = {}
    for raw in (uci_text or "").splitlines():
        line = raw.strip()
        if "=" not in line:
            continue
        lhs, rhs = line.split("=", 1)
        parts = lhs.split(".")
        if len(parts) < 2 or parts[0] != "mwan3":
            continue
        sec = parts[1]
        if sec not in types:
            order.append(sec)
            types[sec] = ""
            opts[sec] = {}
        val = rhs.strip()
        if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
            val = val[1:-1]
        if len(parts) == 2:
            types[sec] = val
        elif len(parts) == 3:
            opts[sec][parts[2]] = val
    return [(s, types[s], opts[s]) for s in order]


def parse_iface_order(uci_text: str) -> List[str]:
    """Interfaces in mwan3 id order (id = index + 1)."""
    return [n for n, t, _ in _uci_sections(uci_text) if t == "interface"]


def parse_mmx_mask(uci_text: str) -> int:
    """Read `mwan3.globals.mmx_mask` from `uci show mwan3`, defaulting to 0x3F00."""
    for name, typ, opt in _uci_sections(uci_text):
        if typ == "globals" or name == "globals":
            raw = opt.get("mmx_mask", "").strip()
            if raw:
                try:
                    val = int(raw, 0)
                    if val > 0:
                        return val
                except ValueError:
                    pass
            break
    return MMX_MASK


def _id_to_mask(ident: int, mask: int = MMX_MASK) -> int:
    """Exact inverse of `_mask_to_id` (mirrors `/lib/mwan3/common.sh:mwan3_id2mask`)."""
    mark = 0
    bit_val = 0
    for bit in range(32):
        if (mask >> bit) & 1:
            if (ident >> bit_val) & 1:
                mark |= 1 << bit
            bit_val += 1
    return mark


def parse_iface_marks(uci_text: str) -> Dict[str, int]:
    """Map each mwan3 interface name to its real fwmark (1-based section order).

    Handles slot gaps (e.g. dial0,1,2,3,6 -> 0x100..0x500) and leading
    non-multidial interfaces (e.g. wan/wan6 ahead of dial0).
    """
    mask = parse_mmx_mask(uci_text)
    return {
        name: _id_to_mask(idx, mask)
        for idx, name in enumerate(parse_iface_order(uci_text), start=1)
    }


def parse_sticky_rules(uci_text: str) -> List[Tuple[str, str]]:
    """(rule, policy) for every mwan3 rule with sticky=1, in rule order."""
    out = []
    for name, typ, opt in _uci_sections(uci_text):
        if typ != "rule" or opt.get("sticky") != "1":
            continue
        policy = opt.get("use_policy", "")
        if _NAME_RE.match(name) and _NAME_RE.match(policy):
            out.append((name, policy))
    return out


def _mask_to_id(mark: int, mask: int) -> int:
    """Inverse of mwan3_id2mask: gather the mark's bits at the mask's set bits."""
    ident = 0
    bit_val = 0
    for bit in range(32):
        if (mask >> bit) & 1:
            if (mark >> bit) & 1:
                ident |= 1 << bit_val
            bit_val += 1
    return ident


def mark_to_device(mark: int, order: List[str], mask: int = MMX_MASK) -> Optional[str]:
    ident = _mask_to_id(mark, mask)
    return order[ident - 1] if 1 <= ident <= len(order) else None


# --- live state parsing ----------------------------------------------------
def parse_pins(rule: str, ipset_text: str, order: List[str],
               mask: int = MMX_MASK) -> List[dict]:
    """Members of `ipset list mwan3_rule_ipv4_<rule>` (hash:ip,mark): client -> dial.

    A member whose mark maps to no interface (a dial removed since) is dropped:
    it pins nobody anywhere."""
    pins = []
    for raw in (ipset_text or "").splitlines():
        m = _MEMBER_RE.match(raw.strip())
        if not m:
            continue
        device = mark_to_device(int(m.group(2), 16), order, mask)
        if device is None:
            continue
        pins.append({
            "rule": rule,
            "client": m.group(1),
            "device": device,
            "ttl": int(m.group(3)) if m.group(3) is not None else None,
        })
    pins.sort(key=lambda p: tuple(int(x) for x in p["client"].split(".")))
    return pins


def _chain_lines(mangle_text: str, chain: str) -> List[str]:
    prefix = f"-A {chain} "
    return [ln for ln in (mangle_text or "").splitlines() if ln.startswith(prefix)]


def policy_members(mangle_text: str, policy: str) -> List[str]:
    """Interfaces currently in `mwan3_policy_<policy>` (offline ones are removed by
    mwan3; each member rule carries `--comment "<iface> <metric> <weight>"`)."""
    devs = set()
    for ln in _chain_lines(mangle_text, f"mwan3_policy_{policy}"):
        m = _COMMENT_RE.search(ln)
        if m:
            devs.add(m.group(1))
    return sorted(devs, key=_natural)


def restore_members(mangle_text: str, rule: str, order: List[str]) -> List[str]:
    """Interfaces that have a restore rule in `mwan3_rule_<rule>`: the
    `-j MARK --set-xmark <id mark>/<mask>` mwan3_set_sticky_iptables inserts
    (the `--set-xmark 0x0/...` companions only clear a stale mark)."""
    devs = set()
    for ln in _chain_lines(mangle_text, f"mwan3_rule_{rule}"):
        m = _XMARK_RE.search(ln)
        if not m or int(m.group(1), 16) == 0:
            continue
        dev = mark_to_device(int(m.group(1), 16), order, int(m.group(2), 16))
        if dev:
            devs.add(dev)
    return sorted(devs, key=_natural)


def rule_health(mangle_text: str, rule: str, policy: str, order: List[str]) -> dict:
    online = policy_members(mangle_text, policy)
    restore = restore_members(mangle_text, rule, order)
    return {"online": online, "restore": restore,
            "ok": bool(online) and online == restore}


def domains_supported(dnsmasq_version: str) -> bool:
    """True when dnsmasq was built with `ipset` (not `no-ipset`; nftset is no use
    to mwan3, whose iptables rules only match kernel ipsets)."""
    for line in (dnsmasq_version or "").splitlines():
        if line.startswith("Compile time options:"):
            return "ipset" in line.split(":", 1)[1].split()
    return False


def parse_balance_mode(mangle_text: str, policy: str = POLICY_NAME) -> str:
    """Detect active balancing mode of `mwan3_policy_<policy>` from mangle dump.

    Returns 'round_robin' (xt_statistic --mode nth with exact rem=N..2 cascade),
    'random' (mwan3 default), 'single' (1 active member), 'none', or 'mixed'.

    Note: `libxt_statistic.c` omits `--packet 0` when printing `iptables -S`
    (0 is the default), so `--every N` with no `--packet` means packet=0.
    """
    lines = _chain_lines(mangle_text, f"mwan3_policy_{policy}")
    members = [ln for ln in lines if _COMMENT_RE.search(ln) and _XMARK_RE.search(ln)]
    if not members:
        return "none"
    if len(members) == 1:
        return "single"

    total = len(members)
    last = members[-1]
    if _STAT_NTH_RE.search(last) or _STAT_RANDOM_RE.search(last):
        return "mixed"

    all_rr = True
    all_rand = True
    for idx, ln in enumerate(members[:-1]):
        rem = total - idx
        m_nth = _STAT_NTH_RE.search(ln)
        m_rand = _STAT_RANDOM_RE.search(ln)
        if m_rand or not m_nth:
            all_rr = False
        else:
            every = int(m_nth.group(1))
            pkt = int(m_nth.group(2)) if m_nth.group(2) is not None else 0
            if every != rem or pkt != 0:
                all_rr = False
        if m_nth or not m_rand:
            all_rand = False
    if all_rr:
        return "round_robin"
    if all_rand:
        return "random"
    return "mixed"


def rewrite_policy_balance_script(
    mangle_text: str,
    policy: str = POLICY_NAME,
    mode: str = "round_robin",
) -> Optional[str]:
    """Build an atomic `iptables-restore -T mangle -w -n` script to switch a
    policy chain between 'round_robin' (`--mode nth`) and 'random' (`--mode random`).

    Returns None if fewer than 2 online members exist or the chain is already
    in `mode` (idempotent no-op). Preserves existing connections via CONNMARK.
    """
    if mode not in BALANCE_MODES:
        raise ValueError(f"invalid balance_mode: {mode!r}")
    chain = f"mwan3_policy_{policy}"
    lines = _chain_lines(mangle_text, chain)
    members: List[str] = []
    tail: List[str] = []
    for ln in lines:
        if _COMMENT_RE.search(ln) and _XMARK_RE.search(ln):
            members.append(ln)
        else:
            tail.append(ln)
    if len(members) < 2:
        return None
    if parse_balance_mode(mangle_text, policy) == mode:
        return None

    out = ["*mangle", f"-F {chain}"]
    total = len(members)
    for idx, raw in enumerate(members):
        rem = total - idx
        cleaned = _STAT_RANDOM_RE.sub("", raw)
        cleaned = _STAT_NTH_RE.sub("", cleaned)
        if rem > 1:
            if mode == "round_robin":
                stat = f" -m statistic --mode nth --every {rem} --packet 0"
            else:
                stat = f" -m statistic --mode random --probability {1.0 / rem:.10f}"
            if " -m comment " in cleaned:
                cleaned = cleaned.replace(" -m comment ", f"{stat} -m comment ", 1)
            else:
                cleaned = cleaned.replace(" -j MARK ", f"{stat} -j MARK ", 1)
        out.append(cleaned)
    out.extend(tail)
    out.append("COMMIT")
    return "\n".join(out) + "\n"


def apply_balance_cmd(restore_payload: str) -> str:
    """Shell command applying an `iptables-restore` payload atomically.

    Matches `/lib/mwan3/common.sh` (`IPT4R="iptables-restore -T mangle -w -n"`).
    """
    return f"iptables-restore -T mangle -w -n <<'__MD_EOF__'\n{restore_payload}__MD_EOF__"


def build_status(glb: Globals, mwan3_uci: str, mangle_text: str,
                 ipset_texts: Dict[str, str], dnsmasq_version: str) -> dict:
    order = parse_iface_order(mwan3_uci)
    mask = parse_mmx_mask(mwan3_uci)
    rules = parse_sticky_rules(mwan3_uci)
    pins: List[dict] = []
    health: Dict[str, dict] = {}
    for rule, policy in rules:
        pins.extend(parse_pins(rule, ipset_texts.get(rule, ""), order, mask))
        health[rule] = rule_health(mangle_text, rule, policy, order)
    return {
        "timeout": glb.sticky_timeout,
        "balance": {
            "mode": glb.balance_mode,
            "active": parse_balance_mode(mangle_text, POLICY_NAME),
        },
        "intranet": {"enabled": glb.intranet_sticky,
                     "ranges": list(glb.intranet_ranges)},
        "service": {"ranges": list(glb.sticky_ranges),
                    "domains": list(glb.sticky_domains)},
        "domains_supported": domains_supported(dnsmasq_version),
        "pins": pins,
        "health": health,
    }


# --- POST /api/sticky validation --------------------------------------------
def _cidr_list(key: str, val) -> List[str]:
    if not isinstance(val, list) or not all(isinstance(v, str) for v in val):
        raise ValueError(f"{key} must be a list of CIDR strings")
    out: List[str] = []
    for item in val:
        try:
            cidr = normalize_cidr(item)
        except ValueError:
            raise ValueError(f"invalid CIDR in {key}: {item!r}")
        if cidr not in out:
            out.append(cidr)
    return out


def _domain_list(val, supported: bool) -> List[str]:
    if not isinstance(val, list) or not all(isinstance(v, str) for v in val):
        raise ValueError("sticky_domains must be a list of domain strings")
    out: List[str] = []
    for item in val:
        dom = item.strip().lower()
        if not _DOMAIN_RE.match(dom):
            raise ValueError(f"invalid domain: {item!r}")
        if dom not in out:
            out.append(dom)
    if out and not supported:
        raise ValueError(UNSUPPORTED_DOMAINS_MSG)
    return out


def _timeout(val) -> int:
    if isinstance(val, str) and val.strip().isdigit():
        val = int(val.strip())
    if isinstance(val, bool) or not isinstance(val, int) or val not in TIMEOUT_CHOICES:
        raise ValueError("sticky_timeout must be one of "
                         + ", ".join(str(t) for t in TIMEOUT_CHOICES))
    return val


def _balance_mode(val) -> str:
    if not isinstance(val, str) or val.strip() not in BALANCE_MODES:
        raise ValueError("balance_mode must be one of " + ", ".join(BALANCE_MODES))
    return val.strip()


def validate_update(data: dict, supported: bool) -> dict:
    """Normalised partial update from a POST body; ValueError on anything bad."""
    known = ("intranet_ranges", "sticky_ranges", "sticky_domains", "sticky_timeout", "balance_mode")
    unknown = sorted(set(data) - set(known))
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(unknown)}")
    out: dict = {}
    for key in known:
        if key not in data:
            continue
        if key == "sticky_timeout":
            out[key] = _timeout(data[key])
        elif key == "balance_mode":
            out[key] = _balance_mode(data[key])
        elif key == "sticky_domains":
            out[key] = _domain_list(data[key], supported)
        else:
            out[key] = _cidr_list(key, data[key])
    if not out:
        raise ValueError("nothing to update")
    return out
