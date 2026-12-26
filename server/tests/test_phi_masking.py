"""Tests for PHI masking. Every name and number is invented. The detector is faked, so no model is needed."""

from __future__ import annotations

import json
import re

import pytest

from server.services.database_operations import MongoConnector
from server.services.phi.detector import DetectorUnavailable, chunks
from server.services.phi.fields import is_sensitive_field
from server.services.phi.lineage import LineageError, mongo_lineage, sql_lineage
from server.services.phi.masker import Masker
from server.services.phi.text import HIDDEN, Span, apply_spans, is_clinical_term, pattern_spans, refine_name

PEOPLE = re.compile(r"\b(?:Danielle|Priya|Okafor|McMurray)\b", re.I)


async def fake_detect(texts):
    return [[Span(m.start(), m.end(), "NAME") for m in PEOPLE.finditer(text)] for text in texts]


async def broken_detect(texts):
    raise DetectorUnavailable("not running")


def smart(lineage=None, **kwargs) -> Masker:
    return Masker(False, lineage, detect=kwargs.pop("detect", fake_detect), **kwargs)


def mongo(query: str):
    return mongo_lineage(MongoConnector({})._parse_query(query))


# --- field names ---


@pytest.mark.parametrize(
    "name",
    ["firstName", "last_name", "patientName", "dob", "dateOfBirth", "birthday", "phoneNumber", "cellPhone", "address1",
     "zip_code", "email", "mrn", "mbi", "encrypted_ssn", "first_name_from_transcript", "queueAssigneeEmail",
     "alternate_phones", "PATIENT_NAME"],
)  # fmt: skip
def test_identifier_fields_are_recognised(name):
    assert is_sensitive_field(name)


@pytest.mark.parametrize(
    "name",
    ["status", "_id", "patientId", "address_id", "phoneNumberNotValidForSMS", "emailSent", "requiresDobValidation",
     "medicareStatus", "programName", "createdAt", "score", "capacity", "excellent", "familyHistoryCount"],
)  # fmt: skip
def test_descriptive_fields_are_kept(name):
    assert not is_sensitive_field(name)


# --- structured results ---


async def test_nested_unknown_json_is_masked_and_useful_data_is_kept():
    row = {
        "_id": "66f0c1d2e3a4b5c6d7e8f901",
        "status": "complete",
        "score": 42,
        "active": True,
        "visitDate": "2026-05-04T10:00:00Z",
        "meta": {"contact": {"nm": "Danielle", "tel": "+15552013344"}},
        "patient": {"name": "Priya", "birthday": "1951-03-14", "phone": 5552013344},
        "note": "Danielle walked 20 min, pain 3/10. McMurray test positive.",
    }
    masked = (await smart().mask([row]))[0]
    assert masked == {
        "_id": row["_id"],
        "status": "complete",
        "score": 42,
        "active": True,
        "visitDate": row["visitDate"],
        "meta": {"contact": {"nm": "[NAME]", "tel": "[PHONE]"}},
        "patient": {"name": HIDDEN, "birthday": HIDDEN, "phone": HIDDEN},
        "note": "[NAME] walked 20 min, pain 3/10. McMurray test positive.",
    }
    assert row["patient"]["name"] == "Priya", "the original must not be modified"


async def test_name_from_a_field_is_removed_from_notes_even_if_the_detector_misses_it():
    row = {"firstName": "Zubeida", "lastName": "May", "note": "zubeida will return in May. Ms. May is well."}
    masked = await smart().mask(row)
    assert "zubeida" not in masked["note"].lower()
    assert masked["note"].startswith("[NAME] will return in")


async def test_json_inside_a_string_and_key_value_pairs():
    masked = await smart().mask(
        {"payload": json.dumps({"firstName": "Zed", "ok": True}), "pairs": [{"k": "lastName", "v": "Zorn"}]}
    )
    assert json.loads(masked["payload"]) == {"firstName": HIDDEN, "ok": True}
    assert masked["pairs"] == [{"k": "lastName", "v": HIDDEN}]


async def test_name_is_kept_for_things_and_hidden_for_people():
    assert (await smart().mask([{"name": "Knee Program"}])) == [{"name": "Knee Program"}]
    people = mongo("db.patients.find({})")
    assert (await smart(people).mask([{"name": "Zed Zorn"}])) == [{"name": HIDDEN}]


async def test_strict_mode_hides_text_and_keeps_structure():
    row = {"status": "complete", "count": 3, "note": "Pain 3/10", "nm": "Zed", "at": "2026-01-02"}
    masked = await Masker(True, detect=broken_detect).mask(row)
    assert masked == {"status": "complete", "count": 3, "note": HIDDEN, "nm": HIDDEN, "at": "2026-01-02"}


async def test_text_is_hidden_when_the_detector_is_down():
    masker = smart(detect=broken_detect)
    assert await masker.mask({"note": "Danielle is well", "status": "open"}) == {"note": HIDDEN, "status": "open"}
    assert masker.detector_failed


async def test_database_errors_do_not_leak_values():
    message = "duplicate key: Key (phone)=(555-201-3344) for 'Danielle'"
    for masker in (smart(), Masker(True), smart(detect=broken_detect)):
        masked = await masker.mask_message(message)
        assert "3344" not in masked and "Danielle" not in masked


# --- text ---


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Call (555) 201-3344 or a.b@example.com", "Call [PHONE] or [EMAIL]"),
        ("DOB: 03/14/1951, seen 05/04/2026", "DOB: [DOB], seen 05/04/2026"),
        ("SSN 123-45-6789, BP 120/80, ROM 0-115", "SSN [SSN], BP 120/80, ROM 0-115"),
        ("Lives at 42 Maple Street with a walker", "Lives at [ADDRESS] with a walker"),
        ("MRN 00482913 on file", "MRN [ID] on file"),
        ("MSH|x\nPID|1||99^^^||DOE^JANE\nPV1|1|O", "MSH|x\n[PATIENT SEGMENT]\nPV1|1|O"),
        ("Oxford 31, 10 reps x 3, 500 mg, 6 weeks", "Oxford 31, 10 reps x 3, 500 mg, 6 weeks"),
    ],
)
def test_patterns(text, expected):
    assert apply_spans(text, pattern_spans(text)) == expected


def test_medical_terms_are_kept_but_people_with_the_same_name_are_not():
    def clinical(text, word):
        start = text.index(word)
        return is_clinical_term(text, start, start + len(word))

    assert clinical("Baker cyst noted", "Baker")
    assert clinical("Parkinson's disease", "Parkinson")
    assert clinical("Takes Eliquis", "Eliquis")
    assert not clinical("Mr. Baker cyst removed", "Mr. Baker")
    assert not clinical("Spoke with Baker today", "Baker")


def test_workspace_can_keep_its_own_words():
    assert is_clinical_term("Ava texted", 0, 3, frozenset({"ava"}))


def test_titles_are_kept_and_surname_first_names_are_covered():
    assert refine_name("Mrs. Okafor called", 0, 11) == (5, 11)
    assert refine_name("Banks, Will - seen", 7, 11) == (0, 11)
    assert refine_name("Per Ann Lee, RN: ok", 4, 11) == (4, 11)


def test_long_text_is_fully_covered_by_chunks():
    text = " ".join(f"word{i}" for i in range(1000))
    covered = {i for offset, piece in chunks(text) for i in range(offset, offset + len(piece))}
    assert all(i in covered for i, c in enumerate(text) if c != " ")
    assert all(text[offset : offset + len(piece)] == piece for offset, piece in chunks(text))


# --- renamed columns ---


@pytest.mark.parametrize(
    ("query", "column"),
    [
        ("SELECT first_name AS x FROM t", "x"),
        ("SELECT UPPER(t.last_name) || '!' AS x FROM t", "x"),
        ("WITH a AS (SELECT dob AS d FROM t) SELECT d AS x FROM a", "x"),
        ("SELECT x FROM (SELECT phone FROM t) AS s(x)", "x"),
        ("SELECT status FROM t UNION ALL SELECT first_name FROM t", "status"),
        ("SELECT payload->>'firstName' AS x FROM t", "x"),
        ("SELECT p::text AS x FROM t p", "x"),
        ("SELECT name AS x FROM patients", "x"),
        ("SELECT CASE WHEN a THEN email ELSE '' END AS x FROM t", "x"),
        ("SELECT string_agg(first_name, ',') AS x FROM t", "x"),
    ],
)
def test_sql_renames_are_followed(query, column):
    assert column in sql_lineage(query, "postgres").derived


def test_sql_without_identifiers_is_untouched():
    lineage = sql_lineage("SELECT status AS s, COUNT(*) AS n FROM visits WHERE first_name = 'A' GROUP BY 1", "postgres")
    assert lineage.derived == set()


@pytest.mark.parametrize(
    "query", ["SELECT UPPER(first_name) FROM t", "SELECT FROM WHERE ((", "SELECT * FROM a UNION SELECT b FROM c"]
)
def test_sql_that_cannot_be_checked_is_refused(query):
    with pytest.raises(LineageError):
        sql_lineage(query, "postgres")


@pytest.mark.parametrize(
    ("stage", "field"),
    [
        ('{$project: {x: "$firstName"}}', "x"),
        ('{$project: {x: {$concat: ["$status", " ", "$contact.lastName"]}}}', "x"),
        ('{$group: {_id: "$email", n: {$sum: 1}}}', "_id"),
        ('{$group: {_id: null, x: {$push: "$phoneNumber"}}}', "x"),
        ('{$addFields: {a: "$dob"}}, {$project: {x: "$a"}}', "x"),
        ('{$sortByCount: "$lastName"}', "_id"),
        ('{$project: {x: {$getField: "firstName"}}}', "x"),
        ('{$project: {x: {$map: {input: "$kin", as: "k", in: "$$k.firstName"}}}}', "x"),
        ('{$facet: {a: [{$project: {x: "$mrn"}}]}}', "x"),
    ],
)  # fmt: skip
def test_mongo_renames_are_followed(stage, field):
    assert field in mongo(f"db.visits.aggregate([{stage}])").derived


def test_mongo_filters_and_counts_still_work():
    query = 'db.visits.aggregate([{$match: {firstName: "A"}}, {$group: {_id: "$status", n: {$sum: 1}}}])'
    assert mongo(query).derived == set()
    assert mongo('db.visits.distinct("firstName")').all_values
    assert not mongo('db.visits.distinct("status")').all_values


# --- ways around the field rules, found in review ---


async def strict(value, lineage):
    return await Masker(True, lineage).mask(value)


@pytest.mark.parametrize(
    ("query", "row"),
    [
        ("SELECT nickname_x AS status FROM t", {"status": "Zed"}),
        ("WITH a AS (SELECT nm AS status FROM t) SELECT status FROM a", {"status": "Zed"}),
        ("SELECT status FROM t UNION SELECT nm FROM t", {"status": "Zed"}),
        ("SELECT json_build_object('status', nm) AS o FROM t", {"o": {"status": "Zed"}}),
        ("SELECT json_object_agg(first_name, 1) AS o FROM t", {"o": {"Zed": 1}}),
        ("SELECT ascii(first_name) AS n FROM t", {"n": 90}),
        ("SELECT length(last_name) AS n FROM t", {"n": 3}),
        ("SELECT first_name = 'Zed' AS n FROM t", {"n": True}),
        ("SELECT to_jsonb(p)->>'x' AS status FROM t p", {"status": "Zed"}),
    ],
)
async def test_sql_output_names_are_not_trusted(query, row):
    masked = json.dumps(await strict([row], sql_lineage(query, "postgres")))
    assert not re.search(r"Zed|90|3|true", masked)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT e.value AS x FROM t p, jsonb_each_text(to_jsonb(p)) e",
        "SELECT value AS x FROM t, json_each(payload)",
        "SELECT * FROM t UNPIVOT(v FOR k IN (first_name, status))",
    ],
)
def test_sql_that_turns_fields_into_rows_is_refused(query):
    with pytest.raises(LineageError):
        sql_lineage(query, "postgres")


@pytest.mark.parametrize(
    ("stages", "row"),
    [
        ('{$project: {status: "$nm"}}', {"status": "Zed"}),
        ('{$project: {a: {$objectToArray: "$$ROOT"}}}, {$unwind: "$a"}, {$project: {status: "$a.v"}}', {"status": "Zed"}),
        ('{$project: {n: {$strLenCP: "$firstName"}}}', {"n": 90}),
        ('{$project: {status: {$getField: "nm"}}}', {"status": "Zed"}),
        ('{$project: {status: {$ifNull: ["$nm", "none"]}}}', {"status": "Zed"}),
        ('{$group: {_id: "$nm", n: {$sum: 1}}}, {$group: {_id: null, r: {$push: {k: "$_id", v: "$n"}}}}, '
         '{$project: {r: {$arrayToObject: "$r"}}}', {"r": {"Zed": 1}}),
        ('{$project: {r: {$setField: {field: "zed", input: "$$ROOT", value: 1}}}}', {"r": {"Zed": 1}}),
        ('{$group: {_id: null, o: {$push: {k: "$firstName", v: 1}}}}, {$project: {o: {$arrayToObject: "$o"}}}', {"o": {"Zed": 1}}),
    ],
)  # fmt: skip
async def test_mongo_output_names_are_not_trusted(stages, row):
    masked = json.dumps(await strict([row], mongo(f"db.t.aggregate([{stages}])")))
    assert "Zed" not in masked and "90" not in masked


def test_mongo_computed_root_is_refused():
    with pytest.raises(LineageError):
        mongo('db.t.aggregate([{$replaceRoot: {newRoot: {$arrayToObject: [[{k: "$firstName", v: 1}]]}}}])')


async def test_useful_groupings_stay_readable_in_strict_mode():
    rows = [{"_id": "complete", "n": 5}]
    lineage = mongo('db.visits.aggregate([{$group: {_id: "$status", n: {$sum: 1}}}])')
    assert await strict(rows, lineage) == rows
    lineage = sql_lineage("SELECT status AS s, COUNT(DISTINCT last_name) AS n FROM t GROUP BY 1", "postgres")
    assert await strict([{"s": "complete", "n": 5}], lineage) == [{"s": "complete", "n": 5}]


async def test_names_used_as_json_keys_are_masked():
    row = {"byPerson": {"Danielle": 3, "Zed Zorn": 1}, "totals": {"open": 2}}
    masked = await Masker(True).mask(row)
    assert masked["totals"] == {"open": 2}
    assert not re.search("Danielle|Zed", json.dumps(masked))
    assert "Danielle" not in json.dumps(await smart().mask(row))


async def test_quoted_error_values_are_hidden_even_if_the_detector_finds_nothing():
    async def find_nothing(texts):
        return [[] for _ in texts]

    masker = Masker(False, detect=find_nothing, query="SELECT pain::int FROM visits")
    assert "Zed" not in await masker.mask_message('invalid input syntax for type integer: "Zed"')
    assert "Zed" not in await masker.mask_message("DETAIL: Failing row contains (1, Zed, null).")
    assert await masker.mask_message('relation "visits" is locked') == 'relation "visits" is locked'


def test_inferred_schema_does_not_repeat_hidden_keys():
    masker = Masker(True, sql_lineage("SELECT json_object_agg(first_name, 1) AS o, id FROM t", "postgres"))
    number = {"type": "integer"}
    schema = {"type": "object", "properties": {"o": {"properties": {"Zed": number}}, "id": number}}
    assert masker.mask_schema(schema)["properties"] == {"o": {}, "id": number}


def test_plain_schema_does_not_repeat_hidden_keys():
    masker = Masker(True, sql_lineage("SELECT json_object_agg(first_name, 1) AS o, id FROM t", "postgres"))
    schema = [{"id": "integer", "o": {"zed": "integer"}, "by": {"Zed Zorn": "integer", "open": "integer"}}]
    assert masker.mask_schema(schema) == [{"id": "integer", "o": {}, "by": {HIDDEN: "integer", "open": "integer"}}]


@pytest.mark.parametrize("is_strict", [True, False])
async def test_phone_stored_as_a_number_under_an_unclear_name(is_strict):
    row = {"contactNo": 5552013344, "alt": [15552013344], "x": 5552013344.0}
    masked = await (Masker(True) if is_strict else smart()).mask(row)
    assert masked == {"contactNo": "[PHONE]", "alt": ["[PHONE]"], "x": "[PHONE]"}
    kept = {"visitId": 5552013344, "createdAt": 1766764800, "ms": 1766764800000, "score": 7, "ratio": 0.5}
    kept |= {"big": float("inf"), "none": float("nan")}
    masked = await (Masker(True) if is_strict else smart()).mask(kept)
    assert str(masked) == str(kept)


async def test_names_and_record_numbers_in_nested_health_records():
    row = {
        "summary": {"patient_info": {"name": "Zed Zorn"}},
        "resource": {"identifier": [{"system": "urn:x", "value": "A778812"}], "name": [{"text": "Zed Zorn"}]},
        "toName": "Zed Zorn",
        "surgeonName": "Zed Zorn",
        "programName": "Knee Program",
    }

    async def find_nothing(texts):
        return [[] for _ in texts]

    masked = await Masker(False, detect=find_nothing).mask(row)
    assert not re.search("Zorn|A778812", json.dumps(masked))
    assert masked["programName"] == "Knee Program"
    assert masked["resource"]["identifier"][0]["system"] == "urn:x"


def test_health_record_paths_are_traced_when_renamed():
    for path in ("payload->'identifier'->0->>'value'", "json_extract_path_text(payload, 'name', 'text')"):
        assert "x" in sql_lineage(f"SELECT {path} AS x FROM t", "postgres").derived
    assert "x" in sql_lineage("SELECT json_extract(payload, '$.identifier[0].value') AS x FROM t", "sqlite").derived
    assert "x" not in sql_lineage("SELECT payload->'score'->>'value' AS x FROM t", "postgres").derived
    assert "x" in mongo('db.t.aggregate([{$project: {x: "$resource.identifier.value"}}])').derived


async def test_query_cannot_rename_a_phone_number_into_a_count():
    lineage = sql_lineage("SELECT contact_no AS total FROM t", "postgres")
    assert await Masker(True, lineage).mask([{"total": 5552013344}]) == [{"total": "[PHONE]"}]
    lineage = mongo('db.t.aggregate([{$project: {visitId: "$contactNo"}}])')
    assert await Masker(True, lineage).mask([{"visitId": 5552013344}]) == [{"visitId": "[PHONE]"}]


async def test_names_in_health_records_are_removed_from_notes_too():
    async def find_nothing(texts):
        return [[] for _ in texts]

    row = {"name": [{"text": "Zed Zorn"}], "contact": {"name": {"given": ["Quilla"]}}, "note": "Zorn met Quilla today"}
    masked = await Masker(False, detect=find_nothing).mask(row)
    assert masked["note"] == "[NAME] met [NAME] today"


@pytest.mark.parametrize(
    "source",
    ["identifier->0->>'value'", "payload->'identifier'", "(p.identifier)->'value'", "resource->'name'->0->>'text'"],
)
def test_sql_health_record_shapes_are_traced(source):
    assert "x" in sql_lineage(f"SELECT {source} AS x FROM t p", "postgres").derived


@pytest.mark.parametrize(
    "expression",
    [
        '"$resource.identifier.0.value"',
        '"$resource.identifier"',
        '{$map: {input: "$identifier", as: "i", in: "$$i.value"}}',
        '{$getField: {field: "value", input: {$first: "$identifier"}}}',
    ],
)
def test_mongo_health_record_shapes_are_traced(expression):
    assert "x" in mongo(f"db.t.aggregate([{{$project: {{x: {expression}}}}}])").derived


def test_ordinary_names_and_values_stay_visible():
    assert not sql_lineage("SELECT name AS program, score->>'value' AS v FROM programs", "postgres").derived
    assert not mongo('db.programs.aggregate([{$project: {program: "$name", v: "$score.value"}}])').derived


async def test_strict_hides_record_numbers_whatever_the_query_calls_them():
    assert await Masker(True).mask([{"x": "A778812", "y": "00778812"}]) == [{"x": HIDDEN, "y": HIDDEN}]


# --- objects renamed by the query ---

PERSON = {"name": "Zed Zorn"}
NAME_OBJECT = [{"text": "Zed Zorn"}]
RECORD = [{"system": "urn:x", "value": "A778812"}]


async def mask_without_detector(row, lineage):
    async def find_nothing(texts):
        return [[] for _ in texts]

    return json.dumps(await Masker(False, lineage, detect=find_nothing).mask([row]))


@pytest.mark.parametrize(
    ("query", "row"),
    [
        ("SELECT COALESCE(identifier, other) AS x FROM t", {"x": RECORD}),
        ("SELECT other || (identifier->>'value') AS x FROM t", {"x": "1 A778812"}),
        ("WITH a AS (SELECT payload->'name' AS n FROM t) SELECT n->>'text' AS m FROM a", {"m": "Zorn"}),
        ("SELECT payload->'name' AS n FROM t", {"n": NAME_OBJECT}),
        ("SELECT patient AS p FROM t", {"p": PERSON}),
        ("SELECT e->>'value' AS x FROM t, jsonb_array_elements(payload->'identifier') e", {"x": "A778812"}),
        ("SELECT value FROM t, jsonb_array_elements(payload->'identifier')", {"value": RECORD[0]}),
        ("SELECT first_name, note AS status FROM t", {"first_name": "Zorn", "status": "Zorn"}),
        ("SELECT mrn AS x FROM t", {"x": 778812}),
    ],
)
async def test_sql_objects_keep_their_meaning_when_renamed(query, row):
    assert not re.search("Zorn|778812", await mask_without_detector(row, sql_lineage(query, "postgres")))


@pytest.mark.parametrize(
    ("stages", "row"),
    [
        ('{$project: {x: {$ifNull: ["$identifier", "$other"]}}}', {"x": RECORD}),
        ('{$project: {x: {$filter: {input: "$identifier", as: "i", cond: true}}}}', {"x": RECORD}),
        ('{$project: {x: {$arrayElemAt: ["$resource.name", 0]}}}', {"x": NAME_OBJECT[0]}),
        ('{$project: {n: "$resource.name"}}, {$project: {m: "$n.text"}}', {"m": "Zorn"}),
        ('{$project: {n: "$resource.name"}}, {$project: {m: "$n"}}, {$project: {o: "$m"}}', {"o": NAME_OBJECT}),
        ('{$project: {p: "$patient"}}, {$project: {q: "$p.name"}}', {"q": "Zorn"}),
        ('{$lookup: {from: "patients", localField: "a", foreignField: "b", as: "p"}}', {"p": [PERSON]}),
        ('{$unionWith: "patients"}', PERSON),
        ('{$replaceRoot: {newRoot: "$patient"}}', PERSON),
    ],
)
async def test_mongo_objects_keep_their_meaning_when_renamed(stages, row):
    assert not re.search("Zorn|778812", await mask_without_detector(row, mongo(f"db.t.aggregate([{stages}])")))


@pytest.mark.parametrize("root", ['"$identifier"', '"$resource.name"', '"$resource.identifier.0"'])
def test_mongo_root_replaced_by_an_identifier_is_refused(root):
    with pytest.raises(LineageError):
        mongo(f"db.t.aggregate([{{$replaceRoot: {{newRoot: {root}}}}}])")


async def test_ordinary_renames_are_not_hidden():
    lineage = sql_lineage(
        "SELECT name AS program, score->>'value' AS v, COUNT(identifier) AS n FROM programs GROUP BY 1, 2", "postgres"
    )
    row = {"program": "knee-90", "v": "7", "n": 3}
    assert json.loads(await mask_without_detector(row, lineage)) == [row]
    stages = (
        '{$project: {program: "$name", system: "$identifier.system", n: {$size: "$identifier"}, v: "$score.value"}}, '
        '{$lookup: {from: "programs", localField: "a", foreignField: "b", as: "p"}}'
    )
    row = {"program": "knee-90", "system": "urn:x/1", "n": 2, "v": 7, "p": [{"name": "knee-90"}]}
    assert json.loads(await mask_without_detector(row, mongo(f"db.programs.aggregate([{stages}])"))) == [row]


@pytest.mark.parametrize(
    "path",
    [
        "json_extract(payload, '$. firstName')",
        "json_extract(payload, '$.identifier[ 0 ].value')",
        "json_extract(payload, '$.\"a b\".firstName')",
    ],
)
def test_spaces_in_a_json_path_do_not_hide_it_from_the_check(path):
    assert "x" in sql_lineage(f"SELECT {path} AS x FROM t", "sqlite").derived


def test_words_in_ordinary_text_are_not_read_as_paths():
    query = "SELECT CASE WHEN score > 5 THEN 'has identifier value' ELSE 'no phone' END AS x FROM t"
    assert not sql_lineage(query, "sqlite").derived


async def test_mongo_lookup_pipeline_knows_it_reads_patients():
    stage = '{$lookup: {from: "patients", pipeline: [{$project: {label: "$name"}}], as: "p"}}'
    lineage = mongo(f'db.programs.aggregate([{stage}, {{$project: {{program: "$name", p: 1}}}}])')
    masked = json.loads(await mask_without_detector({"program": "knee-90", "p": [{"label": "Zorn"}]}, lineage))
    assert masked == [{"program": "knee-90", "p": [{"label": HIDDEN}]}]


@pytest.mark.parametrize("is_strict", [True, False])
@pytest.mark.parametrize(
    "source",
    [
        "payload->>'Date of Birth'",
        "payload->'Patient Info'->>'Date of Birth'",
        "payload#>>'{Patient Info,Date of Birth}'",
        "json_extract_path_text(payload, 'Date of Birth')",
        "jsonb_path_query_first(payload, '$.\"Date of Birth\"')",
        "jsonb_path_query_first(payload, 'strict $.birthDate'::jsonpath)",
        "jsonb_path_query_first(payload, ('lax $.\"Date of Birth\"')::jsonpath)",
        "CAST(payload->>'Date of Birth' AS date)",
        "(payload->>('Date of Birth'))",
        '"Date of Birth"',
    ],
)
async def test_birth_dates_are_hidden_however_the_json_key_is_written(source, is_strict):
    async def find_nothing(texts):
        return [[] for _ in texts]

    lineage = sql_lineage(f"SELECT {source} AS x FROM t", "postgres")
    masked = await Masker(is_strict, lineage, detect=find_nothing).mask([{"x": "1951-03-14"}])
    assert masked == [{"x": HIDDEN}]


async def test_mongo_birth_date_with_spaces_in_its_name():
    for path in ('"$Date of Birth"', '{$getField: "Date of Birth"}', '{$toString: "$info.Date of Birth"}'):
        lineage = mongo(f"db.t.aggregate([{{$project: {{x: {path}}}}}])")
        assert await Masker(True, lineage).mask([{"x": "1951-03-14"}]) == [{"x": HIDDEN}]


@pytest.mark.parametrize("is_strict", [True, False])
@pytest.mark.parametrize(
    ("dialect", "source"),
    [
        ("postgres", "payload['Date of Birth']"),
        ("postgres", "payload['info']['birthDate']"),
        ("postgres", "payload[('Date of Birth')::text]"),
        ("postgres", "jsonb_path_query_first(payload, '$.identifier ? (@.system == \"u\").value')"),
        ("postgres", "jsonb_path_query_first(payload, '$.patient.name ? (@ != \"\")')"),
        ("postgres", "payload->>('birth' || 'Date')"),
        ("postgres", "payload->>(SELECT k FROM keys LIMIT 1)"),
        ("postgres", "payload->>k"),
        ("postgres", "COALESCE(payload->>'Date of Birth', '')"),
        ("postgres", "CASE WHEN a = 1 THEN payload->>'Date of Birth' END"),
        ("duckdb", "json_extract_string(payload, '/Date of Birth')"),
        ("duckdb", "json_extract_string(payload, '/identifier/0/value')"),
        ("duckdb", "payload->>'/patient/name'"),
        ("duckdb", "json_extract_string(payload, '/name/0/text')"),
        ("duckdb", "payload.info['birthDate']"),
        ("mysql", "payload->>'$.\"Date of Birth\"'"),
        ("mysql", "JSON_UNQUOTE(JSON_EXTRACT(payload, '$.birthDate'))"),
        ("sqlite", "payload->>'Date of Birth'"),
        ("snowflake", "payload:info.birthDate::string"),
        ("snowflake", "GET_PATH(payload, 'info.birthDate')"),
        ("databricks", "payload:birthDate"),
        ("databricks", "get_json_object(payload, '$.birthDate')"),
    ],
)
async def test_every_way_to_read_a_json_field_is_traced(dialect, source, is_strict):
    async def find_nothing(texts):
        return [[] for _ in texts]

    lineage = sql_lineage(f"SELECT {source} AS x FROM t", dialect)
    masked = await Masker(is_strict, lineage, detect=find_nothing).mask([{"x": "1951-03-14"}])
    assert masked == [{"x": HIDDEN}]


def test_json_name_of_a_person_is_traced():
    assert "x" in sql_lineage("SELECT payload->>'name' AS x FROM patients", "postgres").derived
    assert "x" not in sql_lineage("SELECT payload->>'name' AS x FROM programs", "postgres").derived
    assert "x" not in sql_lineage("SELECT payload->'program'->>'title' AS x FROM patients", "postgres").derived


@pytest.mark.parametrize(
    "source",
    [
        "CASE WHEN kind = 'phone' THEN 'date of birth missing' ELSE 'first name' END",
        "COUNT(*) FILTER (WHERE channel = 'email')",
        "SUM(CASE WHEN channel IN ('phone', 'email') THEN 1 ELSE 0 END)",
        "date_trunc('month', created_at)",
        "to_char(created_at, 'YYYY-MM')",
        "payload->'scores'->0->>'total'",
        "channel LIKE '%phone%'",
        "'email: ' || kind",
        "COALESCE(kind, 'phone')",
    ],
)
def test_ordinary_text_in_a_query_hides_nothing(source):
    assert not sql_lineage(f"SELECT {source} AS x FROM t", "postgres").derived


@pytest.mark.parametrize(
    ("dialect", "source"),
    [
        ("postgres", "payload->>COALESCE('birthDate', 'x')"),
        ("postgres", "payload->>(CASE WHEN true THEN 'birthDate' END)"),
        ("postgres", "payload->>lower('BIRTHXDATE')"),
        ("postgres", "payload->>replace('birthXDate', 'X', '')"),
        ("postgres", "payload->>substring('abirthDate' from 2)"),
        ("postgres", "payload->>reverse('etaDhtrib')"),
        ("postgres", "payload[concat('birth', 'Date')]"),
        ("postgres", "jsonb_extract_path_text(payload, 'info', 'birth' || 'Date')"),
        ("postgres", "jsonb_path_query_first(payload, ('$.birth' || 'Date')::jsonpath)"),
        ("postgres", "jsonb_path_query_first(payload, '$.*')"),
        ("postgres", "jsonb_path_query_array(payload, '$.**')"),
        ("postgres", "jsonb_path_query_first(payload, '$.keyvalue().value')"),
        ("postgres", "jsonb_path_query_first(payload, '$.\\u0062irthDate')"),
        ("duckdb", "json_extract_string(payload, '$.*')"),
        ("duckdb", "json_extract_string(payload, concat('$.birth', 'Date'))"),
        ("sqlite", "json_extract(payload, '$.a', '$.birth' || 'Date')"),
        ("mysql", "JSON_EXTRACT(payload, '$**.x')"),
        ("snowflake", "GET_PATH(payload, 'birth' || 'Date')"),
        ("databricks", "get_json_object(payload, concat('$.birth', 'Date'))"),
    ],
)
async def test_json_fields_chosen_while_the_query_runs_are_hidden(dialect, source):
    lineage = sql_lineage(f"SELECT {source} AS x FROM t", dialect)
    assert await Masker(True, lineage).mask([{"x": "1951-03-14"}]) == [{"x": HIDDEN}]


@pytest.mark.parametrize(
    ("dialect", "source"),
    [
        ("postgres", "payload->'scores'->>-1"),
        ("postgres", "scores[1]"),
        ("postgres", "scores[1:2]"),
        ("postgres", "payload#>>'{scores,0,total}'"),
        ("postgres", "jsonb_path_query_first(payload, '$.scores[*].total')"),
        ("postgres", "json_build_object('total', total, 'unit', unit)"),
        ("postgres", "jsonb_array_length(scores)"),
        ("postgres", "json_agg(score)"),
        ("sqlite", "json_extract(payload, '$.scores[0].total')"),
        ("duckdb", "json_extract_string(payload, '$.scores[*].total')"),
        ("mysql", "payload->>'$.scores[0].total'"),
        ("snowflake", "payload:scores[0].total::int"),
        ("postgres", "regexp_replace(code, '\\d+', '')"),
    ],
)
def test_ordinary_json_reads_stay_visible(dialect, source):
    assert not sql_lineage(f"SELECT {source} AS x FROM t", dialect).derived
