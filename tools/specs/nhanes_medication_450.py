"""The FAIR Data Demo's NHANES Medication 4.5.0 model as a FHIR R4 Bundle.

The 4.5.0 model revises 4.3.0 so that an Exceptional Value can stand in place of any value: every component the current
SDCStudio publisher writes differently is a revision with a new identifier. Labels, structure and concept links are
4.3.0's, so the rules are too; the mapping is its own, bound to the 4.5.0 model's schema.
"""
from nhanes_medication_430 import *  # noqa: F401,F403
from nhanes_medication_430 import RULES  # noqa: F401

TITLE = "NHANES Medication 4.5.0 (FAIR Data Demo) to HL7 FHIR R4 Bundle"
ID = "nhanes-medication-4.5.0-fhir-r4"
DATE = "2026-12-24"
DESCRIPTION = ("The NHANES Medication 4.5.0 model's values in a FHIR R4 Bundle of type collection: a Patient, a "
               "MedicationStatement with its reasons (ICD-10-CM diagnoses, or NHANES prevention codes under NHANES's own "
               "code system), and the survey's counts as QuestionnaireResponse items.")
