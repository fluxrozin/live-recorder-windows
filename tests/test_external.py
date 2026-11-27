import time

import pytest

from live_recorder_windows.external import Budget, ExternalHeld
from live_recorder_windows.twitcasting import Restricted, parse_current_live, probe_live


def test_default_denies_external_probe():
    class Dedicated:
        dedicated = True

    with pytest.raises(ExternalHeld):
        probe_live(Dedicated(), None)


def test_precharged_budget_and_cooldown_survive_reopening(tmp_path):
    path = tmp_path / "shared.sqlite3"
    expires = time.time() + 90
    Budget(path).reserve("api", maximum=1, seconds=60, expires=expires)
    with pytest.raises(ExternalHeld):
        Budget(path).reserve("api", maximum=1, seconds=60, expires=expires)
    Budget(path).cooldown("api", expires)
    with pytest.raises(ExternalHeld):
        Budget(path).reserve("api", maximum=60, seconds=60, expires=expires)


def test_missing_protection_is_unknown_and_explicit_protection_is_restricted():
    movie = {"id": "17", "is_live": True, "is_protected": False, "is_membership": False}
    with pytest.raises(ExternalHeld, match="アクセス可否"):
        parse_current_live("tester", {"movie": movie})
    movie["is_premier"] = True
    with pytest.raises(Restricted):
        parse_current_live("tester", {"movie": movie})
    movie["is_premier"] = False
    assert parse_current_live("tester", {"movie": movie}).external_id == "17"
