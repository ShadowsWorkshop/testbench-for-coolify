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
    "PAPP-01": (13126, ALL, "Network alias 2024 was not saved"),
    "PAPP-04": (13127, ALL, "Saved an invalid Docker tag after two tags were sent"),
    "PAPP-05": (13127, ALL, "Saved an invalid Docker tag after a digest and a tag were sent"),
    "PAPP-13": (13128, ALL, "The edit saved a relative mount path"),
    "PSVC-16": (13129, ALL, "Expected the long port mapping to start with 18082"),
    "PSVC-01": (13130, ALL, "Rejected URL edit changed the service name"),
    "PDB-01": (13131, ("php",), "PATCH databases expected HTTP 400, got 200"),
    "PDB-07": (13132, ALL, "PATCH databases expected HTTP 200, got 422 for limits_cpus, limits_memory"),
    "PSRV-13": (13133, ALL, "Expected image scanning on for the new server"),
    "PDB-08": (13134, ALL, "PATCH databases expected HTTP 200, got 422 for postgres_conf"),
    "PDB-10": (13135, GO, "POST databases expected HTTP 201, got 422 for s3_storage_uuids"),
    "PAPP-11": (13136, ALL, "PATCH applications expected HTTP 422, got 200"),
    "PSRV-02": (13137, ALL, "Expected SSH port 2222 or 22 after a null port"),
    "PSRV-09": (13137, ALL, "Expected a usable SSH user after a null user"),
    "PSRV-10": (13137, ALL, "Expected the server IP address to remain"),
    "PSRV-16": (13138, ALL, "Expected a destination name that is not empty"),
    "PSRV-01": (13139, ALL, "POST servers expected HTTP 422, got 201"),
    "PDB-06": (13140, ALL, "The null edit removed the storage name"),
    "PAPP-03": (13142, ALL, "Container name prefix 0 was not saved"),
    "PAPP-12": (13142, ALL, "POST applications expected HTTP 201, got 422 for name"),
    "PSVC-14": (13143, ALL, "PATCH services expected HTTP 200, got 422 for is_gzip_enabled"),
    "PDB-03": (13144, ALL, "POST databases expected HTTP 422, got 201"),
    "PSRV-15": (13145, ALL, "POST servers expected HTTP 400, got 201"),
    "PSRV-03": (13146, ("postgres", "php"), "Expected HTTP 201 or 422, got 500"),
    "PAPP-06": (13147, ("php",), "PATCH applications expected HTTP 422, got 500"),
    "PAPP-07": (13147, ("php",), "PATCH applications expected HTTP 422, got 500"),
    "PAPP-08": (13147, ("php",), "PATCH applications expected HTTP 422, got 500"),
    "PAPP-09": (13147, ("php",), "PATCH applications expected HTTP 422, got 500"),
    "PAPP-10": (13147, ALL, "POST applications expected HTTP 422, got (201|500)"),
    "PSVC-03": (13147, ALL, "PATCH services expected HTTP 422, got 500"),
    "PSVC-10": (13147, ALL, "PATCH team expected HTTP 422, got (200|500)"),
    "PDB-02": (13147, ALL, "POST databases expected HTTP 422, got 500"),
    "PDB-05": (13147, ALL, "POST databases expected HTTP 422, got (201|500)"),
    "PSRV-07": (13147, ALL, "PATCH cloud-init-scripts expected HTTP 422, got 500"),
    "PSRV-11": (13147, ALL, "PATCH servers expected HTTP 422, got 500"),
    "PSRV-12": (13147, ALL, "PATCH notifications expected HTTP 422, got 500"),
    "PCPY-11": (13148, ALL, "The copy changed human_name, description, exclude_from_status, is_gzip_enabled, "
                            "is_stripprefix_enabled"),
    "PCPY-10": (13149, ALL, "Two public databases use the same port"),
    "PCPY-04": (13150, ALL, "POST applications expected HTTP 201, got 500"),
    "PPRJ-01": (13151, ALL, "The KeyDB database is missing from the environment details"),
    "PPRJ-02": (13119, ("php",), "POST projects expected HTTP 409, got 500"),
    "PPRJ-03": (13119, ("php",), "PATCH projects expected HTTP 409, got 500"),
    "PPRJ-04": (13152, ALL, "GET projects expected HTTP 200, got 404"),
    "PPRJ-09": (13153, ALL, "The tagged application is missing from the filtered list"),
    "PCON-08": (13154, ALL, "PATCH security expected HTTP 201, got 422 for private_key"),
    "PCON-01": (13155, ALL, "POST gitlab-apps expected HTTP 201, got 500"),
    "PCON-02": (13155, ALL, "POST github-apps expected HTTP 201, got 500"),
    "PCON-03": (13155, ALL, "Expected HTTP 200 or 422, got 500"),
    "PCON-12": (13155, ALL, "Expected HTTP 200 or 422, got 500"),
    "PCPY-06": (13156, ALL, "GET applications expected HTTP 200, got 404"),
    "PCON-05": (13157, ALL, "Expected the custom api_url to remain"),
    "PCON-06": (13157, ALL, "Expected the custom api_url to remain"),
    "PPRJ-06": (13126, ALL, "Network alias 0 was not saved"),
    "PPRJ-07": (13124, ALL, "POST applications expected HTTP 201, got 422 for docker_tag"),
    "PCPY-05": (13158, ALL, "The copy has a variable the original deleted"),
    "PPRJ-05": (13159, ALL, "Watch path 0 was not saved"),
    "PPRJ-11": (13159, ALL, "Destination name 0 was not saved"),
    "PPRJ-08": (13160, ("postgres", "php"), "Expected HTTP 200 or 422, got 500"),
    "PCON-04": (13161, ALL, "Expected HTTP 422, got 500"),
    "PCON-09": (13161, ALL, "Saving the thread ID returned HTTP 500"),
    "PCON-10": (13161, ALL, "Expected HTTP 200 or 422, got 500"),
    "PCON-11": (13161, ("postgres", "php"), "Expected HTTP 200 or 422, got 500"),
    "PRAP-05": (13162, ALL, "Expected an empty mounted file within 30s. Still unavailable"),
    "PRAP-06": (13163, ALL, "The mounted file differs from the saved content"),
    "PRDB-02": (13171, ALL, "Expected a public proxy on port 18211 within 60s. Still unavailable"),
    "PRDB-04": (13172, ALL, "PostgreSQL does not accept connections on its network address"),
    "PRDB-05": (13173, ALL, "The backup of the database with a custom port did not succeed"),
    "PRDB-06": (13174, ALL, "Expected a Redis reply on the public port within 30s. Still unavailable"),
    "PRDB-07": (13175, ALL, "Redis does not use the password of the custom configuration"),
    "PRDB-10": (13176, ALL, "Coolify accepted the restart, but found the old container after 60s. Its record has a skipped start"),
    "PRUP-11": (13179, ALL, "Cleanup removed the second application's retained image"),
    "PRCP-06": (13169, ALL, "POST services expected HTTP 201, got 422 for docker_compose_raw"),
    "PRSV-02": (13164, ALL, "Expected the label com.example.enabled to be true"),
    "PRSV-03": (13165, ALL, "Expected PROBE_WORD to keep its saved literal dollar sign"),
    "PRSV-04": (13166, ALL, "Expected PROBE_UNSET to stay unset"),
    "PRSV-05": (13167, ALL, "POST services expected HTTP 201, got 500"),
    "PRSV-06": (13168, ALL, "Expected /first and /second to use separate volumes"),
    "PRSV-07": (13169, ALL, "POST services expected HTTP 201, got 422 for docker_compose_raw"),
    "PRSV-08": (13170, ALL, "Expected PROBE_MODE from environment, not from build args"),
    # 13113 is the open pull request with the fix.
    "PCON-13": (13113, ALL, "POST gitlab-apps expected HTTP 201, got 422 for html_url"),
}


def reported(case, profile):
    issue, profiles, _ = KNOWN.get(case, (None, (), ""))
    return f"coollabsio/coolify#{issue}" if profile in profiles else None


def known_issue(case, profile, error):
    issue = reported(case, profile)
    return issue if issue and re.fullmatch(KNOWN[case][2], error) else None
