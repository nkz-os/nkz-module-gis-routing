"""Two terms of one IRI: the broker may return either name (Orion-LD and Coraine differ)."""
import pytest

from app.api.routing import _relationship_target
from app.services import operation_store as store

T = "urn:ngsi-ld:ManufacturingMachine:tenant-a:t1"
I = "urn:ngsi-ld:ManufacturingMachine:tenant-a:i1"
S = "urn:ngsi-ld:AgriParcelOperation:tenant-a:src"


def _rel(target):
    return {"type": "Relationship", "object": target}


def _entity(names):
    tractor, implement, source = names
    return {
        "id": "urn:ngsi-ld:AgriParcelOperation:tenant-a:op1",
        "type": "AgriParcelOperation",
        "hasAgriParcel": _rel("urn:ngsi-ld:AgriParcel:p1"),
        tractor: _rel(T), implement: _rel(I), source: _rel(S),
    }


NAMES = [("usesTractor", "usesImplement", "refSourceOperation"),   # Orion-LD
         ("refTractor", "refImplement", "derivedFrom")]            # Coraine


@pytest.mark.parametrize("names", NAMES, ids=["orion-names", "coraine-names"])
def test_operation_detail_reads_either_name(names):
    detail = store.operation_to_detail(_entity(names))
    assert (detail["tractor_id"], detail["implement_id"], detail["source_operation_id"]) == (T, I, S)


@pytest.mark.parametrize("names", NAMES, ids=["orion-names", "coraine-names"])
def test_template_reads_either_name(names):
    d = store.template_to_dict(_entity(names))
    assert (d["equipment_tractor_id"], d["equipment_implement_id"], d["source_operation_id"]) == (T, I, S)


@pytest.mark.parametrize("names", NAMES, ids=["orion-names", "coraine-names"])
def test_materialised_operation_reads_either_name(names):
    e = _entity(names)
    assert _relationship_target(e, "usesTractor") == T
    assert _relationship_target(e, "usesImplement") == I


def test_a_name_without_an_alias_is_read_as_before():
    e = _entity(NAMES[0])
    assert _relationship_target(e, "hasAgriParcel") == "urn:ngsi-ld:AgriParcel:p1"
    assert _relationship_target(e, "hasNothing") == ""
    assert store.operation_to_row(e)["parcel_id"] == "urn:ngsi-ld:AgriParcel:p1"
