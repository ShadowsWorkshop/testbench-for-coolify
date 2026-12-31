"""Bugs already reported to Coolify. Remove an entry when the report marks it FIXED."""
import re

GO = ("postgres", "sqlite")
ALL = GO + ("php",)
BLANK = "GET confirmed a blank name was saved"

# The whole error must match, so a different failure in the same case still fails the run.
KNOWN = {
    "H-13": (13119, ("php",), "PATCH projects expected HTTP 409, got 500"),
    "H-14": (13119, ("php",), "PATCH projects expected HTTP 409, got 500"),
    "H-37": (13120, ALL, rf"PATCH projects expected HTTP 422, got 201\. {BLANK}"),
    "H-38": (13121, ALL, rf"PATCH projects expected HTTP 422, got 200\. {BLANK}"),
    "H-49": (13120, ALL, rf"PATCH projects expected HTTP 422, got 201\. {BLANK}"),
    "H-50": (13121, ALL, rf"PATCH projects expected HTTP 422, got 200\. {BLANK}"),
    "H-61": (13124, ALL, "GET returned latest instead of tag 0"),
    "APP-11": (13124, GO, "Creation lost the zero tag"),
    "H-69": (13125, ALL, r"Expected ports \d+, GET returned 80"),
}


def reported(case, profile):
    issue, profiles, _ = KNOWN.get(case, (None, (), ""))
    return f"coollabsio/coolify#{issue}" if profile in profiles else None


def known_issue(case, profile, error):
    issue = reported(case, profile)
    return issue if issue and re.fullmatch(KNOWN[case][2], error) else None
