"""Compare private snapshots in memory. Emit only field paths, types and counts."""
import json
from collections import Counter
from datetime import datetime

# User-defined maps can use anything as a key. Only recognized schema names go into a public path.
FIELDS = set("""id uuid name description type key value comment status state created_at updated_at deleted_at
    finished_at started_at last_online_at last_seen_at last_used_at expires_at server_status restart_count
    deployment_uuid deployment_url logs count deployments application_id configuration_hash commit commit_message
    config_hash configuration_snapshot configuration_diff server_id server_uuid server_name team_id settings
    user_id owner_id role access members permissions data action metadata resource_name resource_uuid message
    environment environment_id environments project_id project_uuid projects applications databases services
    server servers destination destinations destination_id destination_uuid network ip user port proxy proxy_type version health
    postgresqls redis mongodbs mysqls mariadbs backup_configs latest_log last_execution_at
    sentinel_updated_at sentinel_waiting_since sentinel_token sentinel_custom_url is_sentinel_enabled
    is_sentinel_pull_enabled is_build_server_sentinel_enabled is_sentinel_debug_enabled is_metrics_enabled
    sentinel_metrics_history_days sentinel_metrics_refresh_rate_seconds sentinel_push_interval_seconds
    traffic_ip_mode traffic_topn traffic_sample_threshold traffic_retention_1d_days traffic_retention_1h_days
    geoip_maxmind_license_key geoip_refresh_days is_geoip_enabled is_container_log_archive_enabled
    log_archive_max_file_mb log_archive_max_total_mb log_archive_retention_days
    canvas_position cloud_provider_token_id detected_traefik_version digitalocean_droplet_id
    digitalocean_droplet_status hetzner_server_id hetzner_server_status high_disk_usage_notification_sent
    hostinger_virtual_machine_id hostinger_virtual_machine_status ip_previous is_coolify_host is_validating
    log_drain_notification_sent private_key_id server_metadata swarm_cluster traefik_outdated_info
    unreachable_count unreachable_notification_sent validation_logs vultr_instance_id vultr_instance_status
    is_usable is_reachable concurrent_builds is_buildtime is_runtime is_literal is_multiline is_shown_once
    is_preview env envs environment_variables build_pack dockerfile docker_compose_raw docker_compose domains
    redirect fqdn tags git_repository git_branch image docker_registry_image_name docker_registry_image_tag
    mounts restarts ports_exposes health_check_enabled public_port internal_db_url external_db_url
    postgres_user postgres_password postgres_db mount_path host_path content volume_name persistent_storages
    file_storages storage_uuid frequency enabled command executions size filename save_s3 bucket endpoint
    region private_key private_key_uuid source_id resources revision revisions""".split())


def canonical(value):
    """Match rows without relying on the order of object fields or child lists."""
    if isinstance(value, dict):
        return tuple((key, canonical(item)) for key, item in sorted(value.items()))
    if isinstance(value, list):
        return tuple(sorted(map(canonical, value), key=repr))
    return json.dumps(value)


def index_rows(old, new):
    # Prefer stable identities. Some collections have the same key in production and preview.
    for fields in (("uuid",), ("deployment_uuid",), ("id",), ("key", "is_preview"), ("key",), ("name",)):
        if not all(isinstance(row, dict) and all(row.get(k) is not None for k in fields)
                   for row in old + new):
            continue
        a, b = ({tuple(canonical(row[k]) for k in fields): row for row in rows} for rows in (old, new))
        if len(a) == len(old) and len(b) == len(new):
            return a, b
    # Ignore new columns when matching anonymous rows, including repeated values.
    columns = None
    if old and new and all(isinstance(row, dict) for row in old + new):
        columns = set.intersection(*(set(row) for row in old + new))

    def indexed(rows):
        seen = Counter()
        result = {}
        for row in rows:
            key = canonical({k: row[k] for k in columns} if columns is not None else row)
            seen[key] += 1
            result[key, seen[key]] = row
        return result

    return indexed(old), indexed(new)


def differences(before, after):
    changes = Counter()

    def visit(path, left, right):
        if type(left) is not type(right):
            changes["DIFF", path, f"type {type(left).__name__} to {type(right).__name__}"] += 1
        elif isinstance(left, dict):
            common = left.keys() & right.keys()
            if [k for k in left if k in common] != [k for k in right if k in common]:
                changes["NOTE", path, "field order"] += 1
            for key in sorted(left.keys() | right.keys()):
                # Config exports can have resource names, IDs and variable names as keys.
                field = key if key in FIELDS else "<private key>"
                child = path + "." + field
                if key not in left:
                    changes["NOTE", child, "new field " + type(right[key]).__name__] += 1
                elif key not in right:
                    changes["DIFF", child, "missing field " + type(left[key]).__name__] += 1
                else:
                    visit(child, left[key], right[key])
        elif isinstance(left, list):
            a, b = index_rows(left, right)
            common = a.keys() & b.keys()
            if [k for k in a if k in common] != [k for k in b if k in common]:
                changes["NOTE", path, "row order"] += 1
            for key in common:
                visit(path + "[]", a[key], b[key])
            if a.keys() - common:
                changes["DIFF", path, "missing rows"] += len(a) - len(common)
            if b.keys() - common:
                changes["DIFF", path, "extra rows"] += len(b) - len(common)
        elif left != right:
            if path in ("GET server.sentinel_updated_at", "GET server/sentinel.sentinel_updated_at") or (
                    path.startswith("GET ") and path.endswith(".server.sentinel_updated_at")):
                # The API returns a plain PostgreSQL timestamp. A reset on removal or
                # replacement moves it backwards and must remain a difference.
                try:
                    old, new = (datetime.strptime(t, "%Y-%m-%d %H:%M:%S") for t in (left, right))
                except (TypeError, ValueError):
                    pass
                else:
                    if new != old:
                        if new > old:
                            changes["NOTE", path, "heartbeat advanced"] += 1
                        else:
                            changes["DIFF", path, "heartbeat moved backwards"] += 1
                        return
            # The version and observation times change on a normal update.
            note = (path == "GET version" or "/logs" in path and path.startswith("GET ")
                    or path.endswith((".updated_at", ".last_online_at", ".last_seen_at")))
            changes["NOTE" if note else "DIFF", path, "changed " + type(left).__name__] += 1

    # Top-level keys are fixed names from the test, never API data.
    for label in sorted(before.keys() | after.keys()):
        if label not in after:
            changes["DIFF", label, "missing"] += 1
        elif label not in before:
            changes["DIFF", label, "extra"] += 1
        else:
            visit(label, before[label], after[label])
    return changes
