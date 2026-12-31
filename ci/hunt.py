"""Deterministic API edit sequences shared by the planner, runners and report."""
from base64 import b64encode
from itertools import combinations
from random import Random

HUNTS = {
    "H-01": ("project", "Rename with composed and decomposed Unicode"),
    "H-02": ("project", "Keep punctuation and line breaks in descriptions"),
    "H-03": ("project", "Trim outer whitespace and preserve internal spacing"),
    "H-04": ("project", "Clear descriptions and reapply the edit"),
    "H-05": ("project", "Round-trip minimum and maximum length names"),
    "H-06": ("project", "Reject short and long names atomically"),
    "H-07": ("project", "Reject oversized descriptions and recover"),
    "H-08": ("project", "Preserve a newer description when a name is resubmitted"),
    "H-09": ("project", "Submit name and description changes concurrently"),
    "H-10": ("environment", "Resolve slashes and mixed case after rename"),
    "H-11": ("environment", "Resolve multilingual environment names"),
    "H-12": ("environment", "Reject an exact duplicate environment name"),
    "H-13": ("environment", "Reject case-only collisions with another environment"),
    "H-14": ("environment", "Reject a slash alias of an existing hyphenated name"),
    "H-15": ("environment", "Reject a short rename together with its description"),
    "H-16": ("environment", "Edit and clear environment descriptions"),
    "H-17": ("environment", "Delete and recreate a name without reviving its UUID"),
    "H-18": ("environment", "Submit parallel environment name and description edits"),
    "H-19": ("application", "Keep registry tags and ports across repeated edits"),
    "H-20": ("application", "Round-trip health check methods and response codes"),
    "H-21": ("application", "Reject invalid response codes without saving the path"),
    "H-22": ("application", "Set, clear and restore the maximum restart count"),
    "H-23": ("application", "Reject negative restart counts and recover"),
    "H-24": ("application", "Disable and re-enable a configured health check"),
    "H-25": ("application", "Keep Docker image settings across description edits"),
    "H-26": ("application", "Round-trip CPU and memory limits without deploying"),
    "H-27": ("application", "Change restart policy and description concurrently"),
    "H-28": ("database", "Rename the PostgreSQL database and user independently"),
    "H-29": ("database", "Keep the database name after an invalid health interval"),
    "H-30": ("database", "Clear the health check start delay with zero"),
    "H-31": ("database", "Keep the health interval when disabling checks"),
    "H-32": ("database", "Reject a zero retry count without saving the timeout"),
    "H-33": ("database", "Round-trip Unicode database descriptions"),
    "H-34": ("database", "Reject a negative start period without renaming the user"),
    "H-35": ("database", "Preserve the timeout on repeated interval changes"),
    "H-36": ("database", "Change database and user concurrently"),
    "H-37": ("project", "Keep the project name when a rename is blank"),
    "H-38": ("environment", "Keep the environment name when a rename is blank"),
    "H-39": ("application", "Keep the application name when a rename is blank"),
    "H-40": ("database", "Keep the database resource name when a rename is blank"),
    "H-41": ("project", "Preserve numeric names and a zero description across partial edits"),
    "H-42": ("environment", "Resolve the new name and retire the old link after each rename"),
    "H-43": ("application", "Keep numeric image tags across port changes"),
    "H-44": ("database", "Clear and restore descriptions without losing the configured database"),
    "H-45": ("project", "Reject stale edits after recreating a same-named project"),
    "H-46": ("environment", "Reject stale edits after recreating a same-named environment"),
    "H-47": ("application", "Keep memory limits when a fractional CPU edit is invalid"),
    "H-48": ("database", "Keep memory limits when a fractional CPU edit is invalid"),
    "H-49": ("project", "Reject whitespace-only project names independently of empty strings"),
    "H-50": ("environment", "Reject whitespace-only environment names independently of empty strings"),
    "H-51": ("variables", "Edit production and preview comments independently"),
    "H-52": ("variables", "Keep build and runtime flags through partial updates"),
    "H-53": ("variables", "Clear a comment and save a zero string"),
    "H-54": ("variables", "Reject an oversized comment without changing build flags"),
    "H-55": ("variables", "Repeat a mixed production and preview batch in reverse order"),
    "H-56": ("variables", "Stop an invalid batch before the next variable changes"),
    "H-57": ("variables", "Read back a rejected batch and retry with a corrected last item"),
    "H-58": ("variables", "Update one key in both scopes in the same batch"),
    "H-59": ("variables", "Preserve simultaneous comment and flag edits"),
    "H-60": ("variables", "Recognize a duplicate variable key pasted with spaces"),
    "H-61": ("docker", "Keep a separate image tag of zero on creation"),
    "H-62": ("docker", "Split a pasted tag from a nested repository with a registry port"),
    "H-63": ("docker", "Preserve the order of multiple exposed image ports"),
    "H-64": ("docker", "Accept a 128-character tag and reject 129 characters"),
    "H-65": ("docker", "Reject malformed image tags and accept corrected tags"),
    "H-66": ("docker", "Reject out-of-range image ports and accept both boundaries"),
    "H-67": ("docker", "Infer the Dockerfile port or use 80 without EXPOSE"),
    "H-68": ("docker", "Prefer explicit Dockerfile ports over EXPOSE"),
    "H-69": ("docker", "Read lowercase and mixed-case EXPOSE instructions"),
    "H-70": ("docker", "Use the first exposed port across build stages"),
    "H-71": ("docker", "Reject unencoded Dockerfiles and accept the encoded text"),
    "H-72": ("docker", "Keep the requested build stage and reject invalid target names"),
    "H-73": ("application", "Change a nested image repository separately from its tag"),
    "H-74": ("application", "Keep the repository when a tag edit is invalid"),
    "H-75": ("application", "Keep the tag when one exposed port is invalid"),
    "H-76": ("application", "Save a tag and exposed ports concurrently"),
}

TRIALS = 6


def docker_creations(case, rng):
    """Create four stopped apps. Only compare fields visible in the ordinary API response."""
    repo = f"localhost:5000/team{rng.randrange(10000)}/web"
    port = str(rng.randrange(8100, 9000))
    tag = f"v{rng.randrange(10000)}.2-rc_1"

    def image(version, ports=port, *, pasted=False, invalid=None):
        saved = dict(docker_registry_image_name=repo, docker_registry_image_tag=version, ports_exposes=ports)
        fields = dict(saved)
        if pasted:
            fields["docker_registry_image_name"] += ":" + fields.pop("docker_registry_image_tag")
        return dict(action="dockerimage", fields=fields, invalid=invalid, expected=saved if not invalid else {})

    def file(body, ports=port, *, target=None, override=False, invalid=None):
        content = "FROM scratch\n" + body + "\n"
        fields = dict(dockerfile=content if invalid == "dockerfile" else b64encode(content.encode()).decode())
        saved = dict(ports_exposes=ports)
        if override:
            fields["ports_exposes"] = ports
        if target is not None:
            fields["dockerfile_target_build"] = saved["dockerfile_target_build"] = target
        return dict(action="dockerfile", fields=fields, invalid=invalid, expected=saved if not invalid else {})

    expose = "EXPOSE " + port
    match case:
        case "H-61":
            return [image(value) for value in ("00", "0001", tag, "0")]
        case "H-62":
            return [image(value, pasted=True) for value in (tag, "RC.2", "2026-12-31", "1_2")]
        case "H-63":
            return [image(tag, ports) for ports in (port + ",80", "80," + port, "443,80," + port, port)]
        case "H-64":
            limit = tag.ljust(128, "x")
            return [image(limit), image(limit + "x", invalid="docker_registry_image_tag"), image(tag), image(limit)]
        case "H-65":
            return [image("-bad", invalid="docker_registry_image_tag"), image(tag),
                    image("two words", invalid="docker_registry_image_tag"), image("two-words")]
        case "H-66":
            return [image(tag, "0", invalid="ports_exposes"), image(tag, "1"),
                    image(tag, "65536", invalid="ports_exposes"), image(tag, "65535")]
        case "H-67":
            return [file(expose), file("# " + expose, "80"), file(expose + "/tcp"), file("  " + expose + "\r")]
        case "H-68":
            return [file(expose, ports, override=True) for ports in ("80", "443,80", "8080", "80,443")]
        case "H-69":
            return [file(keyword + " " + port) for keyword in ("EXPOSE", "expose", "Expose", "eXpOsE")]
        case "H-70":
            # Coolify documents the first EXPOSE port, even when a later stage has its own.
            return [file(f"EXPOSE {build}\nFROM scratch AS runtime\n{expose}", build)
                    for build in ("3000", "8080", "80", "443")]
        case "H-71":
            return [file(body, invalid=error) for body in (expose, "# test\n" + expose)
                    for error in ("dockerfile", None)]
        case "H-72":
            body = f"FROM scratch AS preview\n{expose}\nFROM scratch AS release\n{expose}"
            return [file(body, target="preview"), file(body, target="bad name", invalid="dockerfile_target_build"),
                    file(body, target="release"), file(body, target="bad/name", invalid="dockerfile_target_build")]
    raise ValueError("Unknown Docker case")


def sequence(seed, case, trial):
    """Four actions on a fresh resource. Every value is synthetic."""
    rng = Random(f"{seed}/{case}/{trial}")
    if HUNTS[case][0] == "docker":
        return docker_creations(case, rng)

    def text(n=10):
        return "".join(rng.choices("acbXYé東京ΔЖ한글123", k=n))

    def edit(status=None, **fields):
        return dict(action="patch", fields=fields, status=status)

    def parallel(left, right):
        return dict(action="parallel", fields=[left, right])

    def repeat(first, other):
        return [first, first, other, first]

    def reject(valid, invalid):
        return [valid, invalid, valid, invalid]

    def number():
        return rng.randint(2, 30)

    x, y = text(), text()
    db = f"db_{rng.randrange(1000000)}"
    user = f"user_{rng.randrange(1000000)}"
    match case:
        case "H-01":
            return [edit(name=prefix + text()) for prefix in ("Café ", "Cafe\u0301 ", "서울 ", "Zürich ")]
        case "H-02":
            return [edit(description=txt + x) for txt in ("Team's copy ", 'QA "blue" ', "line\nnext ", "R&D + ")]
        case "H-03":
            return [edit(name=f"   {text()}  {text()}   ") for _ in range(4)]
        case "H-04" | "H-16":
            return [edit(description=x), edit(description=None), edit(description=y), edit(description="")]
        case "H-05":
            return [edit(name=text(n)) for n in (3, 255, 254, 4)]
        case "H-06":
            return [edit(422, name=text(n), description=text()) for n in (1, 2, 256, 257)]
        case "H-07":
            return reject(edit(description=x), edit(422, name=y, description=text(256)))
        case "H-08":
            return repeat(edit(name=x), edit(description=y))
        case "H-09" | "H-18":
            return [parallel(dict(name="team-" + text()), dict(description=text())) for _ in range(4)]
        case "H-10":
            return [edit(name="QA/Test-" + text()) for _ in range(4)]
        case "H-11":
            return [edit(name=p + text()) for p in ("東京", "분기", "ñ", "Été")]
        case "H-12" | "H-13" | "H-14":
            alias = {"H-12": "qa-blue", "H-13": "QA-Blue", "H-14": "qa/blue"}[case]
            return reject(edit(name=x), edit(409, name=alias, description=y))
        case "H-15":
            return reject(edit(description=x), edit(422, name=text(2), description=y))
        case "H-17":
            return [edit(name=x), dict(action="delete"), dict(action="recreate", name=x), edit(name=y)]
        case "H-19":
            return repeat(edit(docker_registry_image_tag=f"v{number()}.0"), edit(ports_exposes=str(8000 + number())))
        case "H-20":
            return [edit(health_check_method=m, health_check_return_code=code)
                    for m, code in zip(("GET", "HEAD", "POST", "OPTIONS"), rng.sample([100, 200, 204, 301, 599], 4))]
        case "H-21":
            return [edit(422 if code in (99, 600) else 200, health_check_return_code=code,
                         health_check_path=f"/ready/{number()}") for code in (200, 99, 204, 600)]
        case "H-22":
            return [edit(max_restart_count=n) for n in (number(), 0, number(), 0)]
        case "H-23":
            return reject(edit(description=x), edit(422, max_restart_count=-number(), description=y))
        case "H-24" | "H-31":
            return [edit(health_check_interval=number()), edit(health_check_enabled=True),
                    edit(health_check_enabled=False), edit(health_check_enabled=True)]
        case "H-25":
            return repeat(edit(description=x), edit(docker_registry_image_tag=f"release-{number()}"))
        case "H-26":
            return [edit(limits_cpus=str(n), limits_memory=f"{number() * 32}m") for n in (1, 2, 1, 3)]
        case "H-27":
            return [parallel(dict(max_restart_count=number()), dict(description=text())) for _ in range(4)]
        case "H-28":
            return [edit(postgres_user=user), edit(postgres_db=db), edit(postgres_user=user+"a"), edit(postgres_db=db+"b")]
        case "H-29":
            return reject(edit(postgres_db=db), edit(422, postgres_db=db+"b", health_check_interval=0))
        case "H-30":
            return [edit(health_check_start_period=n) for n in (number(), 0, number(), 0)]
        case "H-32":
            return reject(edit(health_check_timeout=number()), edit(422, health_check_retries=0, health_check_timeout=90))
        case "H-33":
            return [edit(description=text(n)) for n in (3, 128, 255, 10)]
        case "H-34":
            return reject(edit(postgres_user=user), edit(422, postgres_user=user+"b", health_check_start_period=-1))
        case "H-35":
            return repeat(edit(health_check_interval=number()), edit(health_check_timeout=number()))
        case "H-36":
            return [parallel(dict(postgres_db=db+str(i)), dict(postgres_user=user+str(i))) for i in range(4)]
        case "H-37" | "H-38" | "H-39" | "H-40":
            return [edit(name="team-" + x), edit(422, name=""), edit(name="team-" + y), edit(422, name="   ")]
        case "H-41":
            return [edit(name=f"00{number()}"), edit(description="0"), edit(name="000"), edit(description=x)]
        case "H-42":
            return [dict(edit(name=prefix + x), action="rename_lookup")
                    for prefix in ("Release #", "QA+", "team/", "test & ")]
        case "H-43":
            return [edit(docker_registry_image_tag="0"), edit(ports_exposes=str(8000 + number())),
                    edit(docker_registry_image_tag="0001"), edit(ports_exposes="8080")]
        case "H-44":
            return [edit(postgres_db=db, description=x), edit(description=""),
                    edit(description="0"), edit(description=None)]
        case "H-45" | "H-46":
            label = "stage-" + x.lower()
            return [edit(name=label), dict(action="delete"), dict(action="recreate", name=label),
                    dict(action="stale_patch", fields=dict(name="late-" + y), status=404)]
        case "H-47" | "H-48":
            memory = f"{number() * 32}m"
            return [edit(limits_cpus="0.5", limits_memory=memory), edit(limits_cpus="1.25"),
                    edit(422, limits_cpus="1,5", limits_memory="16m"), edit(limits_cpus="0.75")]
        case "H-49" | "H-50":
            return [edit(name="team-" + x), edit(422, name="   "), edit(name="team-" + y), edit(422, name="\t ")]
        case "H-51":
            return [edit(key="BENCH_A", is_preview=preview, comment=text()) for preview in (False, True, True, False)]
        case "H-52":
            return [edit(key="BENCH_A", is_buildtime=False), edit(key="BENCH_A", comment=x),
                    edit(key="BENCH_A", is_buildtime=True), edit(key="BENCH_A", is_runtime=False)]
        case "H-53":
            return [edit(key="BENCH_A", comment=value) for value in (x, None, "0", y)]
        case "H-54":
            return reject(edit(key="BENCH_A", comment=text(256)),
                          edit(422, key="BENCH_A", comment=text(257), is_buildtime=False))
        case "H-55" | "H-56" | "H-57" | "H-58":
            first = dict(key="BENCH_A", comment=x, is_buildtime=False)
            last = dict(key="BENCH_A" if case == "H-58" else "BENCH_B", is_preview=True, comment=y)
            good = dict(action="bulk", data=[first, last], status=201)
            reverse = dict(good, data=[last, first])
            if case == "H-56":
                return [dict(action="bulk", data=[dict(first, comment=text(257)), last], status=422),
                        good, reverse, good]
            if case == "H-57":
                return [dict(action="bulk", data=[first, dict(last, comment=text(257))], status=422,
                             check_first=True),
                        good, reverse, good]
            return [good, reverse, good, reverse]
        case "H-59":
            return [parallel(dict(key="BENCH_A", comment=text()), dict(key="BENCH_A", is_buildtime=flag))
                    for flag in (False, True, False, True)]
        case "H-60":
            return reject(edit(key="BENCH_A", comment=x),
                          dict(action="post", fields=dict(key="  BENCH_A ", comment=y, value="fixture"), status=409))
        case "H-73":
            return repeat(edit(docker_registry_image_name=f"localhost:5000/team{number()}/api"),
                          edit(docker_registry_image_tag=f"RC-{number()}"))
        case "H-74":
            return reject(edit(docker_registry_image_name=f"localhost:5000/team{number()}/web"),
                          edit(422, docker_registry_image_name="localhost:5000/other", docker_registry_image_tag="bad tag"))
        case "H-75":
            return reject(edit(docker_registry_image_tag=f"v{number()}"),
                          edit(422, ports_exposes="8080,65536", docker_registry_image_tag="other"))
        case "H-76":
            return [parallel(dict(docker_registry_image_tag=f"v{i}-{number()}"),
                             dict(ports_exposes=f"{8000+i},443")) for i in range(4)]
    raise ValueError("Unknown hunt case")


def shortest(steps, reproduces):
    """Test shorter subsequences first, preserving the failing action and its order."""
    for size in range(len(steps)):
        for prefix in combinations(steps[:-1], size):
            candidate = [*prefix, steps[-1]]
            # A stale edit only tests name reuse after the original rename, deletion and recreation.
            if steps[-1]["action"] == "stale_patch" and len(candidate) != len(steps):
                continue
            # A recreated environment needs a preceding deletion.
            if any(s["action"] == "recreate" for s in candidate) and not any(
                    s["action"] == "delete" for s in candidate):
                continue
            if reproduces(candidate):
                return candidate
    return None
