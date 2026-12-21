"""TDD: pure parsing/validation behind /api/sticky and /api/traffic.

The fixtures under tests/fixtures/sticky are anonymized router-shaped examples (see its README):
the broken state mwan3 leaves behind (sticky chains without restore rules) and
the same chain right after `mwan3_set_user_rules` rebuilt it.
"""
import pathlib

import pytest

from multidial import sticky
from multidial.config import Globals

FIX = pathlib.Path(__file__).parent / "fixtures" / "sticky"


def _fx(name):
    return (FIX / name).read_text()


def _fixed_mangle():
    """The broken dump with md_svc's chain replaced by the rebuilt one."""
    kept = [ln for ln in _fx("mangle_broken.txt").splitlines()
            if not ln.startswith("-A mwan3_rule_md_svc ")]
    return "\n".join(kept) + "\n" + _fx("chain_md_svc_rebuilt.txt")


ORDER = ["dial0", "dial1", "dial2", "dial3", "dial6"]


class TestMarkMapping:
    def test_interface_order_follows_uci_declaration_order(self):
        assert sticky.parse_iface_order(_fx("uci_mwan3.txt")) == ORDER

    @pytest.mark.parametrize("mark,dev", [
        ("0x00000100", "dial0"), ("0x200", "dial1"), ("0x00000400", "dial3"),
        ("0x500", "dial6"),
    ])
    def test_mark_to_device(self, mark, dev):
        assert sticky.mark_to_device(int(mark, 16), ORDER) == dev

    @pytest.mark.parametrize("mark", [0x0, 0x600, 0x10000])
    def test_unmapped_mark_is_none(self, mark):
        assert sticky.mark_to_device(mark, ORDER) is None

    def test_sticky_rules_with_their_policy(self):
        assert sticky.parse_sticky_rules(_fx("uci_mwan3.txt")) == [
            ("md_intra0", "md_balanced"),
            ("md_intra1", "md_balanced"),
            ("md_svc", "md_balanced"),
        ]


class TestPins:
    def test_pins_from_fixture_ipset(self):
        pins = sticky.parse_pins("md_svc", _fx("ipset_md_svc.txt"), ORDER)
        assert pins == [
            {"rule": "md_svc", "client": "192.0.2.139", "device": "dial3", "ttl": 257},
            {"rule": "md_svc", "client": "192.0.2.178", "device": "dial0", "ttl": 251},
        ]

    def test_large_ipset_parses_every_member(self):
        pins = sticky.parse_pins("md_intra0", _fx("ipset_md_intra0.txt"), ORDER)
        assert len(pins) == 75
        assert all(p["device"] in ORDER for p in pins)

    def test_empty_or_failed_ipset_has_no_pins(self):
        assert sticky.parse_pins("md_svc", "", ORDER) == []
        assert sticky.parse_pins("md_svc", "ipset v7: The set with the given name does not exist",
                                 ORDER) == []


class TestHealth:
    def test_policy_members_are_the_commented_marks(self):
        members = sticky.policy_members(_fx("mangle_broken.txt"), "md_balanced")
        assert members == ORDER

    def test_broken_chain_has_no_restore_rules(self):
        assert sticky.restore_members(_fx("mangle_broken.txt"), "md_svc", ORDER) == []

    def test_rebuilt_chain_restores_every_online_member(self):
        assert sticky.restore_members(_fixed_mangle(), "md_svc", ORDER) == ORDER

    def test_health_false_when_restore_rules_missing(self):
        h = sticky.rule_health(_fx("mangle_broken.txt"), "md_svc", "md_balanced", ORDER)
        assert h == {"online": ORDER, "restore": [], "ok": False}

    def test_health_true_after_rebuild(self):
        h = sticky.rule_health(_fixed_mangle(), "md_svc", "md_balanced", ORDER)
        assert h == {"online": ORDER, "restore": ORDER, "ok": True}

    def test_health_false_when_nothing_online(self):
        assert sticky.rule_health("", "md_svc", "md_balanced", ORDER)["ok"] is False

    def test_health_false_when_restore_set_differs(self):
        # drop the dial6 restore pair entirely
        lines = [ln for ln in _fixed_mangle().splitlines()
                 if not (ln.startswith("-A mwan3_rule_md_svc") and "0x500/0x3f00" in ln)]
        h = sticky.rule_health("\n".join(lines) + "\n", "md_svc", "md_balanced", ORDER)
        assert h["restore"] == ["dial0", "dial1", "dial2", "dial3"]
        assert h["ok"] is False


class TestDomainsSupported:
    def test_no_ipset_means_unsupported(self):
        assert sticky.domains_supported(_fx("dnsmasq_version.txt")) is False

    def test_ipset_means_supported(self):
        text = "Compile time options: IPv6 GNU-getopt DHCP ipset nftset auth\n"
        assert sticky.domains_supported(text) is True

    def test_garbage_means_unsupported(self):
        assert sticky.domains_supported("") is False


class TestTraffic:
    def test_parse_sysfs_bytes(self):
        assert sticky.parse_traffic(_fx("sysfs_bytes.txt")) == {
            "dial0": {"down_bytes": 465477183912, "up_bytes": 673882185173},
            "dial3": {"down_bytes": 260389697928, "up_bytes": 367295686310},
            "dial1": {"down_bytes": 280620995461, "up_bytes": 367420472929},
            "dial2": {"down_bytes": 389433709256, "up_bytes": 384833628628},
            "dial6": {"down_bytes": 308833357309, "up_bytes": 397873519450},
        }

    def test_missing_counters_are_omitted(self):
        got = sticky.parse_traffic("dial0 - 5\ndial1 - -\ndial2 7 8\njunk\n")
        assert got == {"dial0": {"up_bytes": 5},
                       "dial2": {"down_bytes": 7, "up_bytes": 8}}

    def test_command_reads_both_sysfs_counters_per_dial(self):
        cmd = sticky.traffic_cmd(["dial0", "dial3"])
        assert "/sys/class/net/ifb4dial3/statistics/tx_bytes" in cmd
        assert "/sys/class/net/dial3/statistics/tx_bytes" in cmd


class TestBuildStatus:
    def _status(self, mangle):
        return sticky.build_status(
            Globals(intranet_ranges=["10.0.0.0/8", "172.16.0.0/12"], sticky_ranges=["10.90.0.0/16"]), _fx("uci_mwan3.txt"), mangle,
            {"md_intra0": _fx("ipset_md_intra0.txt"),
             "md_intra1": _fx("ipset_md_intra1.txt"),
             "md_svc": _fx("ipset_md_svc.txt")},
            _fx("dnsmasq_version.txt"))

    def test_status_shape_on_broken_router(self):
        st = self._status(_fx("mangle_broken.txt"))
        assert st["timeout"] == 600
        assert st["intranet"] == {"enabled": True,
                                  "ranges": ["10.0.0.0/8", "172.16.0.0/12"]}
        assert st["service"]["domains"] == []
        assert "10.90.0.0/16" in st["service"]["ranges"]
        assert st["domains_supported"] is False
        assert {"rule": "md_svc", "client": "192.0.2.139", "device": "dial3",
                "ttl": 257} in st["pins"]
        assert set(st["health"]) == {"md_intra0", "md_intra1", "md_svc"}
        assert all(h["ok"] is False for h in st["health"].values())

    def test_status_ok_for_the_rebuilt_rule(self):
        st = self._status(_fixed_mangle())
        assert st["health"]["md_svc"] == {"online": ORDER, "restore": ORDER, "ok": True}
        assert st["health"]["md_intra0"]["ok"] is False


class TestValidateUpdate:
    def test_normalises_ranges_and_dedupes(self):
        got = sticky.validate_update(
            {"sticky_ranges": ["10.90.0.0/16", "1.2.3.4", "10.90.0.0/16"]}, False)
        assert got == {"sticky_ranges": ["10.90.0.0/16", "1.2.3.4/32"]}

    def test_empty_list_is_allowed(self):
        assert sticky.validate_update({"intranet_ranges": []}, False) == {"intranet_ranges": []}

    @pytest.mark.parametrize("bad", [
        "10.0.0.0/33", "10.0.0.1/8", "300.1.1.1/8", "abc", "2001:db8::/32", "",
    ])
    def test_rejects_bad_cidr(self, bad):
        with pytest.raises(ValueError):
            sticky.validate_update({"intranet_ranges": [bad]}, False)

    def test_ranges_must_be_a_list_of_strings(self):
        with pytest.raises(ValueError):
            sticky.validate_update({"sticky_ranges": "10.0.0.0/8"}, False)
        with pytest.raises(ValueError):
            sticky.validate_update({"sticky_ranges": [8]}, False)

    @pytest.mark.parametrize("t", [300, 600, 1800, 3600, "1800"])
    def test_timeout_choices(self, t):
        assert sticky.validate_update({"sticky_timeout": t}, False) == {
            "sticky_timeout": int(t)}

    @pytest.mark.parametrize("t", [0, 60, 601, -1, "abc", True, None, 600.5])
    def test_rejects_other_timeouts(self, t):
        with pytest.raises(ValueError):
            sticky.validate_update({"sticky_timeout": t}, False)

    def test_domains_rejected_when_unsupported(self):
        with pytest.raises(ValueError, match="暂不支持域名"):
            sticky.validate_update({"sticky_domains": ["login.example.com"]}, False)

    def test_domains_accepted_and_lowercased_when_supported(self):
        assert sticky.validate_update(
            {"sticky_domains": ["Login.Example.COM"]}, True) == {
            "sticky_domains": ["login.example.com"]}

    def test_empty_domains_ok_when_unsupported(self):
        assert sticky.validate_update({"sticky_domains": []}, False) == {"sticky_domains": []}

    @pytest.mark.parametrize("bad", ["localhost", "a b.com", "x.c", "1.2.3.4", "a.com/x"])
    def test_rejects_bad_domain(self, bad):
        with pytest.raises(ValueError):
            sticky.validate_update({"sticky_domains": [bad]}, True)

    def test_nothing_to_update_is_an_error(self):
        with pytest.raises(ValueError):
            sticky.validate_update({}, False)
        with pytest.raises(ValueError):
            sticky.validate_update({"bogus": 1}, False)


class TestIfaceMarks:
    def test_non_contiguous_slots_map_by_mwan3_order(self):
        uci = _fx("uci_mwan3.txt")
        marks = sticky.parse_iface_marks(uci)
        assert marks == {
            "dial0": 0x100,
            "dial1": 0x200,
            "dial2": 0x300,
            "dial3": 0x400,
            "dial6": 0x500,
        }

    def test_leading_native_wan_and_custom_mmx_mask(self):
        uci = (
            "mwan3.globals=globals\n"
            "mwan3.globals.mmx_mask='0x00F0'\n"
            "mwan3.wan=interface\n"
            "mwan3.dial0=interface\n"
            "mwan3.dial6=interface\n"
        )
        assert sticky.parse_iface_marks(uci) == {
            "wan": 0x10,
            "dial0": 0x20,
            "dial6": 0x30,
        }
        uci_with_rule = (
            uci
            + "mwan3.md_svc=rule\n"
            + "mwan3.md_svc.sticky='1'\n"
            + "mwan3.md_svc.use_policy='md_balanced'\n"
        )
        ipset_txt = "Members:\n192.0.2.10,0x00000030 timeout 200\n"
        st = sticky.build_status(
            Globals(), uci_with_rule, "", {"md_svc": ipset_txt}, ""
        )
        assert st["pins"] == [
            {"rule": "md_svc", "client": "192.0.2.10", "device": "dial6", "ttl": 200}
        ]


class TestBalanceMode:
    def test_detects_random_single_none_and_round_robin_variants(self):
        mangle = _fx("mangle_broken.txt")
        assert sticky.parse_balance_mode(mangle) == "random"
        assert sticky.parse_balance_mode(mangle, policy="wan_only") == "single"
        assert sticky.parse_balance_mode(mangle, policy="missing") == "none"

        rr_script = sticky.rewrite_policy_balance_script(mangle, mode="round_robin")
        assert rr_script is not None
        assert sticky.parse_balance_mode(rr_script) == "round_robin"
        rr_iptables_s = rr_script.replace(" --packet 0", "")
        assert sticky.parse_balance_mode(rr_iptables_s) == "round_robin"

        wrong_every = rr_iptables_s.replace("--every 5", "--every 6")
        assert sticky.parse_balance_mode(wrong_every) == "mixed"
        wrong_pkt = rr_script.replace("--packet 0", "--packet 1", 1)
        assert sticky.parse_balance_mode(wrong_pkt) == "mixed"

    def test_rewrite_random_to_round_robin_and_back_is_exact_and_idempotent(self):
        mangle = _fx("mangle_broken.txt")
        assert sticky.rewrite_policy_balance_script(mangle, mode="random") is None
        assert sticky.rewrite_policy_balance_script(
            mangle, policy="wan_only", mode="round_robin"
        ) is None

        rr = sticky.rewrite_policy_balance_script(mangle, mode="round_robin")
        assert rr is not None
        lines = rr.strip().splitlines()
        assert lines[0] == "*mangle"
        assert lines[1] == "-F mwan3_policy_md_balanced"
        assert lines[-1] == "COMMIT"
        body = lines[2:-1]
        assert len(body) == 5
        assert "--mode nth --every 5 --packet 0" in body[0] and '"dial6 1 5"' in body[0]
        assert "--mode nth --every 4 --packet 0" in body[1] and '"dial3 1 4"' in body[1]
        assert "--mode nth --every 3 --packet 0" in body[2] and '"dial2 1 3"' in body[2]
        assert "--mode nth --every 2 --packet 0" in body[3] and '"dial1 1 2"' in body[3]
        assert "-m statistic" not in body[4] and '"dial0 1 1"' in body[4]

        assert sticky.rewrite_policy_balance_script(rr, mode="round_robin") is None
        rr_iptables_s = rr.replace(" --packet 0", "")
        assert sticky.rewrite_policy_balance_script(rr_iptables_s, mode="round_robin") is None

        back = sticky.rewrite_policy_balance_script(rr_iptables_s, mode="random")
        assert back is not None
        assert "--mode nth" not in back
        assert "--mode random --probability 0.2000000000" in back
        assert "--mode random --probability 0.5000000000" in back
        assert sticky.parse_balance_mode(back) == "random"
        assert sticky.rewrite_policy_balance_script(back, mode="random") is None

    def test_rewrite_preserves_tail_rules_and_rejects_invalid_mode(self):
        mangle = (
            _fx("mangle_broken.txt")
            + "\n-A mwan3_policy_md_balanced -m mark --mark 0x0/0x3f00 -j MARK --set-xmark 0x3f00/0x3f00\n"
        )
        rr = sticky.rewrite_policy_balance_script(mangle, mode="round_robin")
        assert rr is not None
        lines = rr.strip().splitlines()
        assert lines[-2].endswith("--set-xmark 0x3f00/0x3f00")
        assert lines[-1] == "COMMIT"

        with pytest.raises(ValueError):
            sticky.rewrite_policy_balance_script(mangle, mode="weighted")

    def test_validate_update_and_build_status_balance_mode(self):
        assert sticky.validate_update({"balance_mode": "round_robin"}, False) == {
            "balance_mode": "round_robin"
        }
        assert sticky.validate_update({"balance_mode": "random"}, False) == {
            "balance_mode": "random"
        }
        with pytest.raises(ValueError):
            sticky.validate_update({"balance_mode": "bogus"}, False)
        with pytest.raises(ValueError):
            sticky.validate_update({"balance_mode": 123}, False)

        glb = Globals(balance_mode="round_robin")
        st = sticky.build_status(
            glb, _fx("uci_mwan3.txt"), _fx("mangle_broken.txt"), {}, ""
        )
        assert st["balance"] == {"mode": "round_robin", "active": "random"}

    def test_hotplug_awk_rewrites_and_is_idempotent(self):
        import re
        import shutil
        import subprocess

        awk_bin = shutil.which("awk")
        if not awk_bin:
            pytest.skip("awk not installed on host")
        script = (pathlib.Path(__file__).parent.parent / "hotplug" / "17-multidial-sticky").read_text()
        m = re.search(r"awk '\n(.*?)\n\t\t'\)", script, re.S)
        assert m, "awk block not found in hotplug/17-multidial-sticky"
        awk_prog = m.group(1)

        chain_rules = "\n".join(
            ln for ln in _fx("mangle_broken.txt").splitlines()
            if ln.startswith("-A mwan3_policy_md_balanced ")
        ) + "\n"
        res = subprocess.run([awk_bin, awk_prog], input=chain_rules, text=True, capture_output=True)
        assert res.returncode == 0, res.stderr
        assert sticky.parse_balance_mode(res.stdout) == "round_robin"
        assert "*mangle\n-F mwan3_policy_md_balanced\n" in res.stdout
        assert res.stdout.strip().endswith("COMMIT")

        rr_lines = "\n".join(
            ln for ln in res.stdout.splitlines() if ln.startswith("-A ")
        ) + "\n"
        res2 = subprocess.run([awk_bin, awk_prog], input=rr_lines, text=True, capture_output=True)
        assert res2.returncode == 2 and res2.stdout == ""
        res3 = subprocess.run(
            [awk_bin, awk_prog],
            input=rr_lines.replace(" --packet 0", ""),
            text=True,
            capture_output=True,
        )
        assert res3.returncode == 2 and res3.stdout == ""

        res_bad_pkt = subprocess.run(
            [awk_bin, awk_prog],
            input=rr_lines.replace("--packet 0", "--packet 1", 1),
            text=True,
            capture_output=True,
        )
        assert res_bad_pkt.returncode == 0, res_bad_pkt.stderr
        assert sticky.parse_balance_mode(res_bad_pkt.stdout) == "round_robin"

        single = chain_rules.splitlines()[-1] + "\n"
        res4 = subprocess.run([awk_bin, awk_prog], input=single, text=True, capture_output=True)
        assert res4.returncode == 2 and res4.stdout == ""

        assert 'conntrack -D -m "${_ct_mark}/${MMX_MASK}"' in script
        assert script.index('conntrack -D -m') < script.index('has_sticky=0')
