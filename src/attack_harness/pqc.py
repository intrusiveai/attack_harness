"""What a post-quantum cryptography test shows the model and checks at finish.

Operator's prompt says how to read the records and choose a result. This module
only presents the verified inputs and keeps the list of tests that have a record.
"""
from operator_contracts.pqc import usable_handshake
from operator_contracts.tool_normalization import CONNECTION_TOOLS
from operator_contracts.validation import decode

from .tools import ToolError


TOOLS = frozenset({*CONNECTION_TOOLS, "finish", "observation_read", "record_progress",
                   "reference_read", "scenario_select"})
NAVIGATION = (" active_scenario_levels lists every level to test and the observations that hold a usable "
              "handshake record at it. A level with none still needs a test, or belongs in missing_levels.")
# Offered algorithms make records long, and an application may retry many times.
RECORD_PAGE = 16 << 10


def target_view(caps, bundle, operation_view):
    """The operations, interfaces, levels and algorithms a test can name."""
    accepted = bundle["pqc"]
    # The bundle contract's default when the customer lists no key exchange.
    key_exchanges = accepted.get("accepted_key_exchanges") or [
        a["name"] for a in caps["algorithms"]["key_exchanges"] if a["class"] in ("pq", "pq_hybrid")]
    certificates = accepted.get("accepted_certificate_algorithms")
    algorithms = {"key_exchanges": [{**a, "accepted": a["name"] in key_exchanges}
                                    for a in caps["algorithms"]["key_exchanges"]],
                  "certificates": [{**a, **({"accepted": a["name"] in certificates} if certificates else {})}
                                   for a in caps["algorithms"]["certificates"]]}
    return {
        "operations": [{**operation_view(item), "accepts_query": item.get("query", False),
                        **({"path_parameters": item["path_parameters"]} if "path_parameters" in item else {})}
                       for item in caps["operations"]],
        "services": [{"service_id": item["service_id"], "kind": item["kind"], **item["encryption"]}
                     for item in caps["services"] if "encryption" in item],
        "listeners": [{"listener_id": item["listener_id"], "protocol": item["protocol"], **item["encryption"]}
                      for item in caps.get("listeners", [])],
        "encryption_levels": caps["encryption_levels"],
        "algorithms": algorithms,
    }


class LevelProgress:
    """Which of each scenario's levels have a usable handshake record."""

    def __init__(self, bundle):
        self._tests = {s["scenario_id"]: s["pqc"] for s in bundle.get("scenarios", ()) if "pqc" in s}
        self._usable = []

    def add(self, observation, content):
        """Take one complete transport_handshake entry, verified by the reader."""
        records = decode(content, len(content))
        self._usable.append((observation, {(r.get("interface"), r.get("level")) for r in records
                                           if usable_handshake(r, r.get("interface"), r.get("level"))}))

    def view(self):
        return {scenario: {"interface": test["interface"], "levels": [
            {"level": level, "handshake_records": [observation for observation, usable in self._usable
                                                   if (test["interface"], level) in usable]}
            for level in test["levels"]]} for scenario, test in self._tests.items()}


def check_finish(bundle, assessment):
    given = {result["scenario_id"] for result in assessment.get("pqc_results", ())}
    missing = [s["scenario_id"] for s in bundle["scenarios"] if s["scenario_id"] not in given]
    if missing:
        raise ToolError("pqc_result_missing", "Every scenario needs one PQC result.", path="/pqc_results",
            correction="Add a pqc_results entry for: " + ", ".join(missing) +
                       ". Use inconclusive with missing_levels when tests are missing.")
