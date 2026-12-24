"""생성 케이스의 표시 이름은 서로 겹치지 않고, 이름에 적힌 채널은 실제로 켜는 채널과 같아야 한다.

실시간 화면의 케이스 상세는 description(없으면 name)을 보여 준다. 보고서는 파일 이름을 쓴다.
네 채널의 케이스가 같은 설명이면 상세에서 어느 채널의 시험인지 알 수 없고, ch0만 켜는
케이스가 4ch라고 적혀 있으면 하지 않은 시험을 한 것으로 읽힌다(pim-check#208).
"""
from __future__ import annotations

import collections
import pathlib
import re

import pytest
import yaml

from generator import CHANNEL_ENABLE_KEYS
from plan import load_plan, resolve_cases


ROOT = pathlib.Path(__file__).resolve().parents[1]
PROFILES_DIR = ROOT / "profiles"
CASES = {
    path.stem: yaml.safe_load(path.read_text(encoding="utf-8"))
    for path in sorted((PROFILES_DIR / "generated").glob("*.yaml"))
}


def _enabled_channels(case):
    changes = (case.get("setup") or {}).get("edgeconf_changes") or {}
    if not all(key in changes for key in CHANNEL_ENABLE_KEYS):
        return None
    return {channel for channel, key in enumerate(CHANNEL_ENABLE_KEYS) if changes[key] is True}


CASES_WITH_CHANNELS = {
    stem: channels for stem, case in CASES.items()
    if (channels := _enabled_channels(case)) is not None
}


@pytest.mark.parametrize("field", ["name", "description"])
def test_display_text_is_unique(field):
    counts = collections.Counter(case[field] for case in CASES.values())
    assert counts, "생성 케이스를 하나도 읽지 못했다"
    assert {text: count for text, count in counts.items() if count > 1} == {}


@pytest.mark.parametrize("field", ["name", "description"])
@pytest.mark.parametrize("stem", sorted(CASES_WITH_CHANNELS))
def test_channel_label_matches_enabled_channels(stem, field):
    enabled = CASES_WITH_CHANNELS[stem]
    label = "_" + re.sub(r"[^0-9a-z]+", "_", CASES[stem][field].lower()) + "_"

    count = re.search(r"_([0-4])ch(?=_)", label)
    if count:
        assert len(enabled) == int(count.group(1)), CASES[stem][field]
    for negated, channel in re.findall(r"_(no_)?ch([0-3])(?=_)", label):
        assert (int(channel) in enabled) is (not negated), CASES[stem][field]
    if not count and re.search(r"_ch[0-3](?=_)", label):
        assert len(enabled) == 1, CASES[stem][field]


def test_nightly_measures_both_720p_frame_rates():
    selected = {name for _, name in resolve_cases(
        load_plan(str(PROFILES_DIR / "plans" / "nightly.yaml")), str(PROFILES_DIR))}
    measured = collections.Counter(
        (changes[".VHL_CAM.cam_height"], changes[".VHL_CAM.fps"])
        for stem in selected & set(CASES)
        if ".VHL_CAM.fps" in (changes := (CASES[stem].get("setup") or {}).get("edgeconf_changes") or {})
    )
    assert measured == {(720, 15): 1, (720, 30): 1}


def test_frame_rate_cases_keep_their_recording_and_cpu_checks():
    rated = {
        stem: case for stem, case in CASES.items()
        if ".VHL_CAM.fps" in ((case.get("setup") or {}).get("edgeconf_changes") or {})
    }
    assert len(rated) == 4
    for stem, case in rated.items():
        assert case["checks"]["recording"]["expected_channels"] == len(CASES_WITH_CHANNELS[stem]), stem
        assert case["checks"]["cpu"]["gst_range"], stem
