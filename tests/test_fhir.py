"""The NHANES mappings: conformant FHIR R4 Bundles, byte-stable, lookups where the model binds the code, and every
Exceptional Value written exactly."""
from __future__ import annotations

import io
import json
import re
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from lxml import etree

from sdc_mapper import DECLARED, ERROR, LOOKUP, NOT_REPRESENTABLE, PRESERVED, VALID, Engine, load_mapping
from sdc_gdr2fhir import FHIRMapper, mapping_path
from sdc_gdr2fhir.writer import _validator

ROOT = Path(__file__).resolve().parents[1]
MODELS = [("nhanes-participant", "xy8upneajsb8vdcmnve01g6g"), ("nhanes-medication", "epbdfmvxc3gbh5f66hhb3o2m"),
          ("nhanes-participant-4.2.3", "eehpfapwgvxtzdrofgstdcfs"),   # 4.2.3: the corrected pregnancy codes
          ("nhanes-participant-4.2.4", "tp5pg0u4dasqarie0b3ujn2u"),   # 4.2.4: the corrected value bindings
          ("nhanes-participant-4.3.0", "drjvqb171q9pqwcdq6nxxrr4"),   # 4.3.0: Exceptional Values
          ("nhanes-medication-4.3.0", "plc9gto1kzy244g1r2op257f"),    # 4.3.0: Exceptional Values, NHANES prevention codes
          ("nhanes-participant-4.3.1", "fafj69kdii37997sy7dpsz13"),   # 4.3.1: NIH CDE answers without exact-match claims
          ("nhanes-participant-4.5.0", "iaffblv1bi8vnevlw001yxln"),   # 4.5.0: an Exceptional Value can stand for any value
          ("nhanes-medication-4.5.0", "d2gn54secwgfuc02zjecjags")]
PARTICIPANT = MODELS[0]
SDC4 = "https://semanticdatacharter.com/ns/sdc4/"


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    return Engine(schema_dir=tmp_path_factory.mktemp("schemas"))


def records(model):
    return sorted((ROOT / "samples" / model[0] / "records").glob("*.xml"))


def run(engine, model, xml: bytes, mapping=None):
    return engine.map_record(xml, FHIRMapper(), mapping or load_mapping(mapping_path(model[1])),
                             directory=str(ROOT / "samples" / model[0]))


def bundle(r) -> dict:
    return json.loads(r.files["Bundle.json"])


def resources(b, kind):
    return [e["resource"] for e in b["entry"] if e["resource"]["resourceType"] == kind]


def observation(b, text):
    return next(o for o in resources(b, "Observation") if o["code"].get("text") == text)


def with_participant(engine, need):
    """The first participant record whose Bundle has what `need` looks for."""
    for f in records(PARTICIPANT):
        r = run(engine, PARTICIPANT, f.read_bytes())
        if need(bundle(r)):
            return f.read_bytes(), r
    pytest.skip("no sample record has it")


@pytest.mark.parametrize("model", MODELS, ids=lambda m: m[0])
def test_every_record_is_a_conformant_bundle(engine, model):
    for f in records(model):
        r = run(engine, model, f.read_bytes())
        assert r.outcome == VALID, (f.name, r.errors)
        b = bundle(r)
        assert b["resourceType"] == "Bundle" and b["type"] == "collection"
        for e in b["entry"]:
            assert not list(_validator(e["resource"]["resourceType"]).iter_errors(e["resource"])), f.name
            assert e["fullUrl"] == f"urn:uuid:{e['resource']['id']}"


@pytest.mark.parametrize("model", MODELS, ids=lambda m: m[0])
def test_bundles_are_byte_stable(engine, model):
    xml = records(model)[0].read_bytes()
    assert run(engine, model, xml).files == run(engine, model, xml).files


def test_every_reference_points_to_the_bundles_patient(engine):
    _, r = with_participant(engine, lambda b: len(b["entry"]) > 3)
    b = bundle(r)
    patient = b["entry"][0]
    assert patient["resource"]["resourceType"] == "Patient"
    refs = [o["subject"]["reference"] for o in resources(b, "Observation") + resources(b, "QuestionnaireResponse")]
    assert refs and set(refs) == {patient["fullUrl"]}


def test_where_the_model_binds_the_code_the_value_is_a_lookup(engine):
    _, r = with_participant(engine, lambda b: any(o["code"].get("text") == "Hemoglobin" for o in resources(b, "Observation")))
    classes = {v["label"]: v["class"] for v in r.report.values}
    assert classes["Hemoglobin"] == LOOKUP and classes["Administrative Gender"] == LOOKUP
    assert classes["Respondent Sequence Number (SEQN)"] == DECLARED
    hgb = observation(bundle(r), "Hemoglobin")
    assert hgb["code"]["coding"] == [{"system": "http://loinc.org", "code": "718-7"}]
    assert hgb["valueQuantity"]["system"] == "http://unitsofmeasure.org" and hgb["valueQuantity"]["code"] == "g/dL"
    prov = [v for v in r.report.values if v["path"][1:2] in (["PROV Activity"], ["Audit Event"])]
    assert prov and all(v["class"] == NOT_REPRESENTABLE and "time zone" in v["note"] for v in prov)


def test_blood_pressure_is_a_panel_with_ucum_millimetres_of_mercury(engine):
    _, r = with_participant(engine, lambda b: any(o["code"].get("text") == "Blood pressure panel"
                                                 for o in resources(b, "Observation")))
    bp = observation(bundle(r), "Blood pressure panel")
    codes = {c["code"]["coding"][0]["code"]: c["valueQuantity"] for c in bp["component"]}
    assert set(codes) <= {"8480-6", "8462-4"} and codes
    assert all(q["code"] == "mm[Hg]" for q in codes.values())


# ---------------------------------------------------------------- Exceptional Values
NS = {"sdc4": SDC4}


def with_ev(xml: bytes, label: str, code: str, name: str) -> bytes:
    """The record with a source Exceptional Value on the first value of the component with this label."""
    from sdcreader import load_package, read_model
    model = read_model(load_package(ROOT / "samples" / PARTICIPANT[0], PARTICIPANT[1]))
    ids = {c.ct_id for c in model.components.values() if c.label == label}
    tree = etree.parse(io.BytesIO(xml))
    found = next(el for el in tree.getroot().iter() if isinstance(el.tag, str)
                 and el.tag.startswith(f"{{{SDC4}}}ms-") and el.tag.split("ms-", 1)[1] in ids)
    after = found.find("sdc4:act", NS)
    if after is None:
        after = found.find("label")
    ev = etree.Element(f"{{{SDC4}}}{code}")
    etree.SubElement(ev, "ev-name").text = name
    after.addnext(ev)
    return etree.tostring(tree)


def test_an_observation_value_says_why_it_is_absent(engine):
    xml, _ = with_participant(engine, lambda b: any(o["code"].get("text") == "Hemoglobin" for o in resources(b, "Observation")))
    r = run(engine, PARTICIPANT, with_ev(xml, "Hemoglobin", "ASKR", "Asked and Refused"))
    assert r.outcome == VALID, r.errors
    hgb = observation(bundle(r), "Hemoglobin")
    assert "valueQuantity" not in hgb
    assert hgb["dataAbsentReason"]["coding"] == [
        {"system": "http://terminology.hl7.org/CodeSystem/data-absent-reason", "code": "asked-declined"}]
    assert [(e["code"], e["class"], e["target_code"]) for e in r.report.exceptional] == [
        ("ASKR", PRESERVED, "data-absent-reason#asked-declined")]


def test_a_null_flavor_data_absent_reason_lacks_is_written_exactly(engine):
    xml, _ = with_participant(engine, lambda b: True)
    r = run(engine, PARTICIPANT, with_ev(xml, "Annual Household Income (INDHHIN2)", "INV", "Invalid"))
    if not any(e["label"] == "Annual Household Income (INDHHIN2)" for e in r.report.exceptional):
        pytest.skip("the first record has no household income")
    qr = resources(bundle(r), "QuestionnaireResponse")[0]
    income = next(i for i in qr["item"] if i["text"] == "Annual Household Income (INDHHIN2)")
    assert income["answer"] == [{"_valueString": {"extension": [
        {"url": "http://hl7.org/fhir/StructureDefinition/iso21090-nullFlavor", "valueCode": "INV"}]}}]
    assert r.report.exceptional[0]["class"] == PRESERVED


def test_an_absent_gender_carries_the_extension(engine):
    xml, _ = with_participant(engine, lambda b: True)
    r = run(engine, PARTICIPANT, with_ev(xml, "Administrative Gender", "ASKU", "Asked but Unknown"))
    patient = resources(bundle(r), "Patient")[0]
    assert "gender" not in patient
    assert patient["_gender"]["extension"] == [
        {"url": "http://hl7.org/fhir/StructureDefinition/data-absent-reason", "valueCode": "asked-unknown"}]


def test_every_null_flavor_is_preserved():
    table = FHIRMapper.ev_table
    assert len(table) == 16 and all(r.cls == PRESERVED for r in table.values())
    assert table["ASKR"].target_code == "data-absent-reason#asked-declined"
    assert table["INV"].target_code == "v3-NullFlavor#INV"


# ---------------------------------------------------------------- refused mappings
def edited(model, tmp_path, change):
    doc = yaml.safe_load(mapping_path(model[1]).read_text())
    change(doc)
    p = tmp_path / "m.yaml"
    p.write_text(yaml.safe_dump(doc, sort_keys=False))
    return load_mapping(p)


def test_a_component_with_no_rule_is_an_incomplete_mapping(engine, tmp_path):
    m = edited(PARTICIPANT, tmp_path, lambda d: d.update(rules=[r for r in d["rules"] if not r.get("to", "").endswith("/gender")]))
    r = run(engine, PARTICIPANT, records(PARTICIPANT)[0].read_bytes(), m)
    assert r.outcome == ERROR and "Administrative Gender" in r.errors[0]["reason"]


def test_a_mapping_cannot_change_how_an_exceptional_value_is_written(engine, tmp_path):
    m = edited(PARTICIPANT, tmp_path, lambda d: d.update(exceptional_values={"ASKR": {"class": "lost"}}))
    r = run(engine, PARTICIPANT, records(PARTICIPANT)[0].read_bytes(), m)
    assert r.outcome == ERROR and "exactly" in r.errors[0]["reason"]


def test_an_element_fhir_does_not_have_is_an_error_not_a_guess(engine, tmp_path):
    def change(d):
        for r in d["rules"]:
            if r.get("to", "").endswith("/gender"):
                r["to"] = r["to"].replace("/gender", "/sex")
    r = run(engine, PARTICIPANT, records(PARTICIPANT)[0].read_bytes(), edited(PARTICIPANT, tmp_path, change))
    assert r.outcome == ERROR and "sex is not an element" in r.errors[0]["reason"]


# ---------------------------------------------------------------- the HL7 FHIR validator, where it is installed
VALIDATOR = os.environ.get("FHIR_VALIDATOR_JAR", "")


@pytest.mark.validator
@pytest.mark.skipif(not (shutil.which("java") and VALIDATOR and Path(VALIDATOR).exists()),
                    reason="needs Java and FHIR_VALIDATOR_JAR (the HL7 FHIR validator, validator_cli.jar)")
def test_the_hl7_validator_finds_no_errors(engine, tmp_path):
    for model in MODELS:
        f = tmp_path / f"{model[0]}.json"
        f.write_bytes(run(engine, model, records(model)[0].read_bytes()).files["Bundle.json"])
        out = subprocess.run(["java", "-jar", VALIDATOR, str(f), "-version", "4.0.1"], capture_output=True, text=True)
        assert "*FAILURE*" not in out.stdout and out.returncode == 0, out.stdout[-4000:]


# ---------------------------------------------------------------- what FHIR R4 asks beyond the record (4.0.3)
SURVEY_CYCLE = {"start": "2017-01-01", "end": "2018-12-31"}


def test_every_observation_is_dated_by_the_survey_cycle(engine):
    """NHANES records carry no examination date; FHIR R4's vital signs profiles require one (declared)."""
    _, r = with_participant(engine, lambda b: bool(resources(b, "Observation")))
    obs = resources(bundle(r), "Observation")
    assert obs and all(o["effectivePeriod"] == SURVEY_CYCLE and "effectiveDateTime" not in o for o in obs)


def test_a_record_s_own_date_wins_over_the_survey_cycle():
    from sdc_gdr2fhir.writer import Builder, Node
    k = ("t",)
    obs = Node("resource", k, children=[Node("resourceType", k, text="Observation"),
                                        Node("effectiveDateTime", k, text="2018-03-04"),
                                        Node("effectivePeriod", k, children=[Node("start", k, text="2017-01-01")])])
    Builder._profiles(obs, {"date-time-over-period"})         # the NHANES mappings' @observation (4.1.0)
    assert obs.child("effectivePeriod") is None and obs.child("effectiveDateTime").text == "2018-03-04"


def test_a_quantity_says_its_unit_as_people_read_it(engine):
    _, r = with_participant(engine, lambda b: any(o["code"].get("text") == "Blood pressure panel"
                                                 for o in resources(b, "Observation")))
    for c in observation(bundle(r), "Blood pressure panel")["component"]:
        if "valueQuantity" in c:
            assert (c["valueQuantity"]["unit"], c["valueQuantity"]["code"]) == ("mmHg", "mm[Hg]")


def test_a_blood_pressure_reading_missing_a_component_says_why(engine):
    """The vital signs profile requires systolic and diastolic; the one the record lacks is absent, reason unknown."""
    _, r = with_participant(engine, lambda b: any(
        "dataAbsentReason" in c for o in resources(b, "Observation") for c in o.get("component", [])))
    for bp in (o for o in resources(bundle(r), "Observation") if o["code"].get("text") == "Blood pressure panel"):
        assert [c["code"]["coding"][0]["code"] for c in bp["component"]] == ["8480-6", "8462-4"]
        for c in bp["component"]:
            assert ("valueQuantity" in c) != ("dataAbsentReason" in c)
            if "dataAbsentReason" in c:
                assert c["dataAbsentReason"]["coding"][0]["code"] == "unknown"


def test_a_coding_display_is_never_the_model_s_label(engine):
    """A Coding's display is the code system's; the model's label is the CodeableConcept's text."""
    for model in MODELS:
        for f in records(model)[:20]:
            assert '"display"' not in run(engine, model, f.read_bytes()).files["Bundle.json"].decode()


# ---------------------------------------------------------------- E-2026-10-01 (4.0.4)
PARTICIPANT_423 = MODELS[2]
PREGNANCY = {"Yes": "LA15173-0", "No": "LA26683-5", "Unknown": "LA4489-6"}


def test_nhanes_participant_4_2_3_answers_pregnancy_with_the_corrected_codes(engine):
    """NHANES Participant 4.2.3 composes the NIH CDE library's correction of "Are you pregnant now?" (E-2026-10-01):
    each answer's LOINC code is the answer's own, not the next value's as in NIH's record and the 4.2.0 model."""
    seen = {}
    for f in records(PARTICIPANT_423):
        if b"ms-zmpqfc6tb0o2hgu8qs6lj8tp" not in f.read_bytes():
            continue
        b = bundle(run(engine, PARTICIPANT_423, f.read_bytes()))
        qr = resources(b, "QuestionnaireResponse")[0]
        for it in qr["item"]:
            if it["text"] == "Are you pregnant now?":
                coding = it["answer"][0]["valueCoding"]
                seen[coding["code"]] = coding["system"]
    assert seen and set(seen) <= set(PREGNANCY.values()) and set(seen.values()) == {"http://loinc.org"}


# ---------------------------------------------------------------- E-2026-10-03 (4.0.5)
PARTICIPANT_424 = MODELS[3]
NCIT = "http://ncicb.nci.nih.gov/xml/owl/EVS/Thesaurus.owl"


def _answers(engine, model):
    """(item text, answer) for every QuestionnaireResponse answer in the model's sample."""
    for f in records(model):
        for qr in resources(bundle(run(engine, model, f.read_bytes())), "QuestionnaireResponse"):
            for it in qr["item"]:
                for a in it.get("answer", []):
                    yield it["text"], a


def test_a_value_the_model_defines_by_a_codebook_is_never_a_coding(engine):
    """E-2026-10-03 defines some values by the agency's codebook (`DEMO_J.htm#DMDCITZN`), not a code: the answer is
    its text, a valueString, while the list's coded values stay Codings; no Coding names a codebook page."""
    strings, codings = set(), set()
    for text, a in _answers(engine, PARTICIPANT_424):
        assert not ("valueCoding" in a and "valueString" in a), (text, a)
        if "valueCoding" in a:
            c = a["valueCoding"]
            assert c.get("code") and c.get("system") and "cdc.gov" not in c["system"], (text, c)
            codings.add((text, c["code"]))
        elif text in ("Citizenship Status (DMDCITZN)", "Education Level - Adults 20+ (DMDEDUC2)"):
            strings.add((text, a["valueString"]))
    assert ("Citizenship Status (DMDCITZN)", "Not a citizen of the US") in strings
    assert ("Education Level - Adults 20+ (DMDEDUC2)", "Less than 9th grade") in strings
    assert ("Citizenship Status (DMDCITZN)", "C90516") in codings


def test_nhanes_participant_4_2_4_answers_with_the_corrected_codes(engine):
    """NHANES Participant 4.2.4 binds each value to a code its terminology confirms (E-2026-10-03): the difficulty
    scale's levels, pregnancy at exam, Mexican American, and the SI cholesterol's LOINC code."""
    seen = {}
    for text, a in _answers(engine, PARTICIPANT_424):
        if "valueCoding" in a:
            seen.setdefault(text, set()).add((a["valueCoding"]["system"], a["valueCoding"]["code"]))
    assert {(NCIT, "C121736"), (NCIT, "C121739")} <= seen["Difficulty Dressing Yourself (PFQ061L)"]
    assert (NCIT, "C17998") not in seen["Difficulty Dressing Yourself (PFQ061L)"]
    assert (NCIT, "C82475") in seen["Pregnancy Status at Exam (RIDEXPRG)"]
    assert (NCIT, "C67114") in seen["Race/Hispanic Origin with NH Asian (RIDRETH3)"]
    for f in records(PARTICIPANT_424):
        b = bundle(run(engine, PARTICIPANT_424, f.read_bytes()))
        si = [o for o in resources(b, "Observation") if o.get("valueQuantity", {}).get("code") == "mmol/L"]
        if si:
            assert si[0]["code"]["coding"][0]["code"] == "14647-2"
            break
    else:
        pytest.skip("no sample record has a cholesterol in mmol/L")



PARTICIPANT_430, MEDICATION_430 = MODELS[4], MODELS[5]
DAR_CODES = {"ASKR": "asked-declined", "ASKU": "asked-unknown", "UNK": "unknown"}
NHANES_RX = "https://wwwn.cdc.gov/Nchs/Data/Nhanes/Public/2017/DataFiles/RXQ_RX_J.htm"
ICD10CM = "http://hl7.org/fhir/sid/icd-10-cm"


def _leaves(o, path=""):
    if isinstance(o, dict):
        for k, v in o.items():
            yield from _leaves(v, f"{path}/{k}")
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from _leaves(v, f"{path}[{i}]")
    else:
        yield path, o


@pytest.mark.parametrize("model", [PARTICIPANT_430, MEDICATION_430], ids=lambda m: m[0])
def test_a_refused_or_unknown_answer_is_a_data_absent_reason_never_a_value(engine, model):
    """4.3.0 (FAIR Data Demo): a refused or don't-know answer is ASKR or ASKU, a medication file's 55555 UNK, in
    place of the value. FHIR writes each as data-absent-reason (dataAbsentReason on an Observation value, the
    extension on any other element) with the matching code, and no value beside it."""
    seen = set()
    for f in records(model):
        xml = f.read_bytes()
        evs = set(re.findall(rb"<sdc4:(ASKR|ASKU|UNK)>", xml))
        if not evs:
            continue
        b = bundle(run(engine, model, xml))
        leaves = list(_leaves(b))
        written = {v for p, v in leaves if (p.endswith("dataAbsentReason/coding[0]/code") or p.endswith("/valueCode"))}
        for ev in evs:
            assert DAR_CODES[ev.decode()] in written, (f.name, ev)
            seen.add(ev.decode())
        for p, v in leaves:   # an absent value's element carries the extension, never the value itself
            if "/_" in p and p.endswith("/valueCode"):
                el = p.split("/_", 1)[1].split("/", 1)[0]
                parent = p.split("/_", 1)[0]
                assert not any(q == f"{parent}/{el}" for q, _ in leaves), (f.name, p)
    assert seen, "no sample record carries an Exceptional Value"


def test_a_prevention_code_is_nhanes_s_own_never_icd10cm(engine):
    """4.3.0: NHANES's prevention reason codes (I21.P, prevent heart attack) are not ICD-10-CM; each is a reasonCode
    Coding under the RXQ_RX_J documentation, the system the model fixes, with NHANES's description as the text."""
    n = 0
    for f in records(MEDICATION_430):
        b = bundle(run(engine, MEDICATION_430, f.read_bytes()))
        for st in resources(b, "MedicationStatement"):
            for rc in st.get("reasonCode", []):
                for c in rc.get("coding", []):
                    if c.get("system") == ICD10CM:
                        assert not c.get("code", "").endswith("P"), (f.name, c)
                    if c.get("system") == NHANES_RX:
                        assert c["code"].endswith("P") and rc.get("text", "").lower().startswith("prevent"), (f.name, rc)
                        n += 1
    assert n >= 10, n


# ---------------------------------------------------------------- document Bundles, profiles, directives, versions (4.1.0)
from sdc_mapper import MappingError  # noqa: E402
from sdc_gdr2fhir import writer  # noqa: E402

CORE = "http://hl7.org/fhir/StructureDefinition/"          # FHIR's own profiles: a synthetic test claims no guide's
LOINC_SYSTEM = "http://loinc.org"


def synthetic(values: dict[str, str], instance_id: str = "test-instance", version: str = "R4") -> dict:
    """A Bundle written by the Builder from paths (`Bundle/entry#comp/resource/status`) and their values, in order."""
    b = writer.Builder(version)
    for path, text in values.items():
        b.put([(step, ("t",)) for step in path.split("/")], text)
    return json.loads(b.finish(instance_id))


PATIENT_ENTRY = {"Bundle/entry#pat/resource/resourceType": "Patient",
                 "Bundle/entry#pat/resource/identifier/value": "p-1"}
COMPOSITION_ENTRY = {"Bundle/entry#comp/resource/resourceType": "Composition",
                     "Bundle/entry#comp/resource/meta/profile": CORE + "Composition",
                     "Bundle/entry#comp/resource/status": "final",
                     "Bundle/entry#comp/resource/type/text": "Synthetic test document",
                     "Bundle/entry#comp/resource/subject/reference": "{Patient}",
                     "Bundle/entry#comp/resource/date": "2026-11-19",
                     "Bundle/entry#comp/resource/author/reference": "{Patient}",
                     "Bundle/entry#comp/resource/title": "Synthetic test document"}
DOCUMENT = {"Bundle/resourceType": "Bundle", "Bundle/type": "document", "Bundle/timestamp": "2026-11-19T10:00:00Z",
            "Bundle/meta/profile": CORE + "Bundle", **PATIENT_ENTRY, **COMPOSITION_ENTRY}


def test_a_document_bundle_has_its_composition_first_an_identifier_and_a_timestamp():
    """bdl-9, bdl-10, bdl-11: the record put the Patient first; the document's Composition is moved before it."""
    b = synthetic(DOCUMENT)
    assert b["type"] == "document" and b["timestamp"] == "2026-11-19T10:00:00Z"
    assert b["identifier"] == {"system": writer.RECORD_SYSTEM, "value": "test-instance"}
    assert [e["resource"]["resourceType"] for e in b["entry"]] == ["Composition", "Patient"]
    composition, patient = b["entry"]
    assert composition["resource"]["subject"]["reference"] == patient["fullUrl"]
    assert composition["resource"]["meta"]["profile"] == [CORE + "Composition"] and b["meta"]["profile"] == [CORE + "Bundle"]


def test_a_document_bundle_without_a_timestamp_is_refused():
    with pytest.raises(MappingError, match="bdl-10"):
        synthetic({k: v for k, v in DOCUMENT.items() if k != "Bundle/timestamp"})


def test_a_document_bundle_without_a_composition_first_is_refused():
    with pytest.raises(MappingError, match="bdl-11"):
        synthetic({k: v for k, v in DOCUMENT.items() if k not in COMPOSITION_ENTRY})
    with pytest.raises(MappingError, match="bdl-11"):
        synthetic({**DOCUMENT, "Bundle/@first": "Patient Composition"})


def test_a_document_bundle_s_own_identifier_needs_a_system_and_a_value():
    with pytest.raises(MappingError, match="bdl-9"):
        synthetic({**DOCUMENT, "Bundle/identifier/value": "doc-1"})
    b = synthetic({**DOCUMENT, "Bundle/identifier/system": "urn:ietf:rfc:3986", "Bundle/identifier/value": "urn:uuid:"
                   "0f6b4d7e-8a51-4f6e-9a0e-3a1f2b3c4d5e"})
    assert b["identifier"]["system"] == "urn:ietf:rfc:3986"          # the mapping's own wins over the record's
    with pytest.raises(MappingError, match="identifier repeats"):
        synthetic({**DOCUMENT, "Bundle/identifier#1/system": "urn:ietf:rfc:3986", "Bundle/identifier#1/value": "a",
                   "Bundle/identifier#2/system": "urn:ietf:rfc:3986", "Bundle/identifier#2/value": "b"})


def test_a_bundle_is_a_collection_with_the_patient_first_unless_the_mapping_says_otherwise():
    plain = {"Bundle/resourceType": "Bundle", **COMPOSITION_ENTRY, **PATIENT_ENTRY}
    b = synthetic(plain)
    assert b["type"] == "collection" and [e["resource"]["resourceType"] for e in b["entry"]] == ["Patient", "Composition"]
    b = synthetic({**plain, "Bundle/@first": "Composition Patient"})
    assert [e["resource"]["resourceType"] for e in b["entry"]] == ["Composition", "Patient"]
    assert not any(k.startswith("@") for k in b)                     # a directive is read, never written


@pytest.mark.parametrize("extra, message", [
    ({"Bundle/type": "transaction"}, "collection and document"),
    ({"Bundle/@frist": "Patient"}, "not a directive"),
    ({"Bundle/@first": "Pateint"}, "not a resource"),
    ({"Bundle/@observation": "survey-cycle"}, "not one of"),
])
def test_a_bundle_type_or_directive_the_writer_does_not_know_is_refused(extra, message):
    with pytest.raises(MappingError, match=message):
        synthetic({"Bundle/resourceType": "Bundle", **PATIENT_ENTRY, **extra})


def test_an_entry_may_declare_more_than_one_profile():
    b = synthetic({"Bundle/resourceType": "Bundle", **PATIENT_ENTRY,
                   "Bundle/entry#pat/resource/meta/profile#1": CORE + "Patient",
                   "Bundle/entry#pat/resource/meta/profile#2": CORE + "DomainResource"})
    assert b["entry"][0]["resource"]["meta"]["profile"] == [CORE + "Patient", CORE + "DomainResource"]


def _observation_bundle(directive: str | None) -> dict:
    o = "Bundle/entry#bp/resource"
    values = {"Bundle/resourceType": "Bundle", **PATIENT_ENTRY,
              f"{o}/resourceType": "Observation", f"{o}/status": "final",
              f"{o}/code/coding/system": LOINC_SYSTEM, f"{o}/code/coding/code": writer.BP_PANEL,
              f"{o}/effectiveDateTime": "2018-03-04", f"{o}/effectivePeriod/start": "2017-01-01",
              f"{o}/component/code/coding/system": LOINC_SYSTEM,
              f"{o}/component/code/coding/code": writer.BP_COMPONENTS[0],
              f"{o}/component/valueQuantity/value": "120"}
    if directive is not None:
        values["Bundle/@observation"] = directive
    return next(e["resource"] for e in synthetic(values)["entry"] if e["resource"]["resourceType"] == "Observation")


def test_the_observation_rules_apply_only_where_the_mapping_names_them():
    """4.1.0: the survey-cycle dating rule and the blood pressure fill are the NHANES mappings', not the writer's."""
    none = _observation_bundle(None)
    assert "effectivePeriod" in none and "effectiveDateTime" in none and len(none["component"]) == 1
    dated = _observation_bundle("date-time-over-period")
    assert "effectivePeriod" not in dated and len(dated["component"]) == 1
    both = _observation_bundle("date-time-over-period blood-pressure-components")
    assert [c["code"]["coding"][0]["code"] for c in both["component"]] == list(writer.BP_COMPONENTS)
    assert both["component"][1]["dataAbsentReason"]["coding"][0]["code"] == "unknown"


def test_the_nhanes_participant_mappings_switch_the_observation_rules_on():
    for model in MODELS:
        doc = yaml.safe_load(mapping_path(model[1]).read_text())
        attributes = next(r for r in doc["rules"] if r.get("to") == "Bundle")["attributes"]
        if "participant" in model[0]:
            assert attributes["@observation"].split() == list(writer.OBSERVATION_RULES), model
        else:
            assert "@observation" not in attributes, model           # the medication models write no Observation


def test_without_the_directive_a_blood_pressure_reading_is_not_filled(engine, tmp_path):
    xml, r = with_participant(engine, lambda b: any(
        "dataAbsentReason" in c for o in resources(b, "Observation") for c in o.get("component", [])))

    def change(d):
        next(r for r in d["rules"] if r.get("to") == "Bundle")["attributes"].pop("@observation")
    off = bundle(run(engine, PARTICIPANT, xml, edited(PARTICIPANT, tmp_path, change)))
    panels = [o for o in resources(off, "Observation") if o["code"].get("text") == "Blood pressure panel"]
    assert panels and not any("dataAbsentReason" in c for o in panels for c in o["component"])


def test_a_mapping_makes_a_document_bundle_end_to_end(engine, tmp_path):
    """The Bundle rule's attributes carry the type, the timestamp, a Composition and its profile: a document of an
    NHANES record, through the engine, with the Composition first (a test of the path, not an NHANES mapping)."""
    c = "entry#comp/resource"

    def change(d):
        next(r for r in d["rules"] if r.get("to") == "Bundle")["attributes"].update({
            "type": "document", "timestamp": "2026-11-19T10:00:00Z", f"{c}/resourceType": "Composition",
            f"{c}/meta/profile": CORE + "Composition", f"{c}/status": "final", f"{c}/type/text": "Synthetic test",
            f"{c}/subject/reference": "{Patient}", f"{c}/date": "2026-11-19", f"{c}/author/reference": "{Patient}",
            f"{c}/title": "Synthetic test"})
    xml = records(PARTICIPANT)[0].read_bytes()
    r = run(engine, PARTICIPANT, xml, edited(PARTICIPANT, tmp_path, change))
    assert r.outcome == VALID, r.errors
    b = bundle(r)
    assert b["type"] == "document" and b["entry"][0]["resource"]["resourceType"] == "Composition"
    assert b["entry"][0]["resource"]["subject"]["reference"] == b["entry"][1]["fullUrl"]
    assert b["entry"][1]["resource"]["resourceType"] == "Patient"


def test_the_fhir_version_is_the_mapping_s_target_version(engine, tmp_path):
    """R4 is the one version shipped; the version a mapping names picks the schema, and another is refused."""
    assert set(writer.VERSIONS) == {"R4"} and writer.FHIR_VERSION == writer.VERSIONS["R4"].number == "4.0.1"
    mapping = load_mapping(mapping_path(PARTICIPANT[1]))
    assert FHIRMapper().target_version == FHIRMapper.for_mapping(mapping).target_version == "R4"
    r5 = edited(PARTICIPANT, tmp_path, lambda d: d["target"].update(version="R5"))
    with pytest.raises(MappingError, match="R5"):
        FHIRMapper.for_mapping(r5)
    with pytest.raises(MappingError, match="R5"):
        writer.Builder("R5")
    r = run(engine, PARTICIPANT, records(PARTICIPANT)[0].read_bytes(), r5)
    assert r.outcome == ERROR and "R5" in r.errors[0]["reason"]


# HL7's validator with an implementation guide's package, where Java and the validator are installed. The guide is
# named by FHIR_VALIDATOR_IG (default the HL7 Europe Laboratory Report guide the first SDCHealth proof uses). The
# synthetic document claims only FHIR's own profiles: this proves the path (the guide loads, the document validates);
# a mapping's claims to the guide's profiles are tested with that mapping.
IG = os.environ.get("FHIR_VALIDATOR_IG", "hl7.fhir.eu.laboratory#2.1.0")


def hl7_validate(path: Path, ig: str | None = None) -> subprocess.CompletedProcess:
    cmd = ["java", "-jar", VALIDATOR, str(path), "-version", writer.FHIR_VERSION] + (["-ig", ig] if ig else [])
    return subprocess.run(cmd, capture_output=True, text=True)


@pytest.mark.validator
@pytest.mark.skipif(not (shutil.which("java") and VALIDATOR and Path(VALIDATOR).exists()),
                    reason="needs Java and FHIR_VALIDATOR_JAR (the HL7 FHIR validator, validator_cli.jar)")
def test_the_hl7_validator_with_a_guide_finds_no_errors_in_a_document(tmp_path):
    f = tmp_path / "document.json"
    f.write_text(json.dumps(synthetic(DOCUMENT), indent=2))
    out = hl7_validate(f, IG)
    assert "*FAILURE*" not in out.stdout and out.returncode == 0, out.stdout[-4000:]


def test_a_reference_may_name_a_tagged_entry_when_several_share_a_type():
    """`{entry#author}` is the fullUrl of the entry tagged `entry#author` (4.2.0): a document has several
    Practitioners; `{Practitioner}` would be ambiguous, and a tag no entry carries is refused."""
    b = synthetic({**DOCUMENT,
                   "Bundle/entry#author/resource/resourceType": "Practitioner",
                   "Bundle/entry#author/resource/name/family": "Author",
                   "Bundle/entry#legal/resource/resourceType": "Practitioner",
                   "Bundle/entry#legal/resource/name/family": "Legal",
                   "Bundle/entry#comp/resource/attester/mode": "legal",
                   "Bundle/entry#comp/resource/attester/party/reference": "{entry#legal}"})
    urls = {e["fullUrl"]: e["resource"] for e in b["entry"]}
    comp = b["entry"][0]["resource"]
    assert urls[comp["attester"][0]["party"]["reference"]]["name"][0]["family"] == "Legal"
    with pytest.raises(MappingError, match="0 entries tagged entry#nobody"):
        synthetic({**DOCUMENT, "Bundle/entry#comp/resource/custodian/reference": "{entry#nobody}"})


def test_plain_text_in_a_narrative_div_is_escaped_xhtml_and_a_record_attribute_is_the_record_s():
    from types import SimpleNamespace
    from sdc_gdr2fhir.mapper import _record_value
    div = [("section", ("k",)), ("text", ("k",)), ("div", ("k",))]
    assert _record_value((div, "a < b & c", None), None)[1] == \
        '<div xmlns="http://www.w3.org/1999/xhtml">a &lt; b &amp; c</div>'
    record = SimpleNamespace(attributes={"dm-language": "en-US"})
    assert _record_value(([("language", ("k",))], "{record:dm-language}", None), record)[1] == "en-US"
    assert _record_value(([("language", ("k",))], "{record:source_instance_id}", None), record) is None


PAIRS_450 = [(MODELS[-3], MODELS[-2]),        # Participant 4.3.1 and 4.5.0
             (MODELS[-4], MODELS[-1])]        # Medication 4.3.0 and 4.5.0


@pytest.mark.parametrize("pair", PAIRS_450, ids=["participant", "medication"])
def test_450_output_matches_the_model_it_revises(engine, pair):
    """FAIR 4.5.0 gives revised components new identifiers and changes no label, structure or concept link. For the
    same source rows, the output holds what the earlier model's does, apart from identifiers, creation times and the
    order the model lists its values in, and both reports give every value the same class."""
    import re
    row = re.compile(rb"urn:fair-data-demo:activity:[^<]+")
    stamp = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[^\s\",|]*|\b20\d{12}\b")

    def clean(text):
        text = stamp.sub("TIME", re.sub(r"[a-z0-9]{24}", "ID", text))
        return re.sub(r"4\.(3\.0|3\.1|5\.0)", "V", text)

    def lines(files):
        """Every element and value of the Bundle, with the path to it, in no order."""
        uuid = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"

        def leaves(x, path):
            if isinstance(x, dict):
                return [leaf for k, y in x.items() for leaf in leaves(y, path + (k,))]
            if isinstance(x, list):           # each item whole, so that a value stays with its own question or code
                return [(path, json.dumps(sorted(leaves(y, ())), default=str)) for y in x]
            return [(path, re.sub(uuid, "UUID", clean(str(x))))]
        return sorted(leaves(json.loads(files["Bundle.json"]), ()))

    def outputs(doc):
        out = {}
        for f in records(doc):
            x = f.read_bytes()
            r = run(engine, doc, x)
            assert r.outcome == VALID, (f.name, r.errors)
            out[row.search(x).group(0)] = (lines(r.files), sorted((v["label"], v["class"]) for v in r.report.values))
        return out
    old, new = pair
    a, b = outputs(old), outputs(new)
    assert len(a) == 200 and set(a) == set(b)
    differing = [k for k in a if a[k] != b[k]]
    assert not differing, (new, differing[:3])
