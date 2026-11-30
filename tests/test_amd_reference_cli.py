"""Drive the optional reference path through the same CLI and daemon clients as the tester."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from cli import amd, amd_references
from runtime import daemon_client

BDF = "0000:03:00.0"
BASE = (3000, 3400, 3800, 4200, 4800)


@pytest.fixture
def scan(monkeypatch, tmp_path):
    state = {"values": BASE, "leased": False, "release_count": 0}
    card = {
        "pci_bus_id": BDF,
        "board_id": "test",
        "can_test_references": True,
        "calibration_references_mv": [v / 4 for v in BASE],
    }
    requests = []

    def rpc(req, **_kwargs):
        requests.append(req.copy())
        if req["method"] == "amd_status":
            card["calibration_references_mv"] = [v / 4 for v in state["values"]]
            return {"cards": [card.copy()]}
        assert req["pci_bus_id"] == BDF
        if req["method"] == "amd_set_references":
            assert tuple(req["expected_references_q2"]) == state["values"]
            assert req["temporary"] is True
            state["leased"] = True
            state["values"] = tuple(
                v - 25 * n for v, n in zip(BASE, req["steps_down"], strict=True)
            )
        else:
            assert req["method"] == "amd_release_offset" and state["leased"]
            state.update(
                values=BASE, leased=False, release_count=state["release_count"] + 1
            )
        return {"pci_bus_id": BDF, "references_q2": list(state["values"])}

    @contextmanager
    def meter(_pci, refs, **_kwargs):
        assert tuple(refs) == tuple(v / 4 for v in BASE)
        yield SimpleNamespace(
            progress=lambda *_: None, result=lambda *_: {"measured": True}
        )

    monkeypatch.setattr(daemon_client, "daemon_payload_request", rpc)
    monkeypatch.setattr(amd_references, "radeon_region_meter", meter)
    monkeypatch.setattr(amd_references, "check_amd_opencl", lambda *_, **_kw: True)
    monkeypatch.setattr(amd_references, "check_amd_q2rtx", lambda *_, **_kw: True)
    monkeypatch.setattr(
        amd_references,
        "benchmark_amd_q2rtx",
        lambda *_a, **_k: SimpleNamespace(fps_avg=60.0, measured_s=60.0),
    )
    monkeypatch.setenv("PENGUIN_BURNER_HOME", str(tmp_path))
    return state, card, requests


def test_plan_and_conflicting_flags_do_not_acquire_a_lease(scan, capsys):
    state, card, requests = scan
    assert amd.dispatch_amd(["--amd-plan", "--amd-profile", "five-zone"]) == 0
    assert "1050" in capsys.readouterr().out
    for extra in ("--amd-vram-max", "--amd-step-mv"):
        flags = [extra, "5"] if extra.endswith("-mv") else [extra]
        with pytest.raises(ValueError):
            amd.dispatch_amd(["--amd-auto-uv", "--amd-profile", "five-zone", *flags])
    card["can_test_references"] = False
    with pytest.raises(ValueError, match="unavailable"):
        amd.dispatch_amd(["--amd-auto-uv", "--amd-profile", "five-zone"])
    assert all(r["method"] == "amd_status" for r in requests)
    assert not state["leased"]


@pytest.mark.parametrize("fail", [False, True])
def test_reference_cli_verifies_the_pinned_table_and_always_releases(
    scan, monkeypatch, capsys, fail
):
    state, _, requests = scan

    def algorithm(original_q2, *, set_steps, measure, log, journal_path):
        assert original_q2 == BASE and state["leased"]
        assert journal_path.name.startswith(BDF) and "test" not in journal_path.name
        set_steps((0, 0, 0, 1, 0))
        assert state["values"][3] == 4175
        row = measure(60)
        assert row["opencl_passed"] and row["q2rtx_passed"] and row["measured"]
        if fail:
            raise RuntimeError("device lost")
        return {"measured_profiles": {}, "region_trials": []}

    monkeypatch.setattr(amd_references, "run_reference_scan", algorithm)
    args = ["--amd-auto-uv", BDF, "--amd-profile", "five-zone"]
    if fail:
        with pytest.raises(RuntimeError, match="device lost"):
            amd.dispatch_amd(args)
    else:
        assert amd.dispatch_amd(args) == 0
        assert '"restored_references_mv"' in capsys.readouterr().out
    assert (
        state["values"] == BASE and state["release_count"] == 1 and not state["leased"]
    )
    assert {r["method"] for r in requests} == {
        "amd_status",
        "amd_set_references",
        "amd_release_offset",
    }


def test_unconfirmed_lease_reply_releases_the_card(scan, monkeypatch):
    state, _, _ = scan
    claim = amd_references.amd_set_references

    def lost_reply(pci, expected, steps):
        claim(pci, expected, steps)
        raise RuntimeError("reply lost")

    monkeypatch.setattr(amd_references, "amd_set_references", lost_reply)
    with pytest.raises(RuntimeError, match="reply lost"):
        amd.dispatch_amd(["--amd-auto-uv", BDF, "--amd-profile", "five-zone"])
    assert not state["leased"] and state["release_count"] == 1
