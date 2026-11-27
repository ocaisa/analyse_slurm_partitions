import argparse
import glob
import json
import os
import shlex
import subprocess
import sys

CONFIG = {"debug": False}
# Global list to track all config files parsed
FILES_READ = []


def run_json_command(cmd):
    """Executes a Slurm command and returns parsed JSON output."""
    if CONFIG["debug"]:
        print(f"[DEBUG] Running Command: {' '.join(cmd)}")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return json.loads(result.stdout)

    except Exception as e:
        if CONFIG["debug"]:
            print(f"[DEBUG ERROR] Command failed: {' '.join(cmd)} -> {e}", file=sys.stderr)
        return {}


def expand_hostlist(nodelist_str):
    """Expands a Slurm hostlist string locally (does not query slurmctld)."""
    if not nodelist_str or nodelist_str.upper() in ["ALL", "NONE"]:
        return []
    try:
        res = subprocess.run(
            ["scontrol", "show", "hostnames", nodelist_str],
            capture_output=True,
            text=True,
            check=True,
        )
        return [n.strip() for n in res.stdout.strip().split("\n") if n.strip()]
    except Exception as e:
        if CONFIG["debug"]:
            print(
                f"[DEBUG ERROR] Hostlist expansion failed for '{nodelist_str}': {e}",
                file=sys.stderr,
            )
        return []


def minutes_to_slurm_time(total_minutes):
    """Converts raw minutes from Slurm JSON into standard Slurm time string."""
    if not isinstance(total_minutes, int) or total_minutes <= 0:
        return "UNLIMITED"
    days = total_minutes // 1440
    remaining_minutes = total_minutes % 1440
    hours = remaining_minutes // 60
    minutes = remaining_minutes % 60
    if days > 0:
        return f"{days}-{hours:02d}:{minutes:02d}:00"
    return f"{hours:02d}:{minutes:02d}:00"


def parse_gres_field(gres_str):
    """Parses NodeName Gres strings (e.g., 'gpu:a100:4,nvme:1') into GPU count and type."""
    if not gres_str or gres_str.upper() == "NONE":
        return 0, None

    total_gpus = 0
    gpu_types = set()

    for item in gres_str.split(","):
        item = item.strip()
        if not item.lower().startswith("gpu"):
            continue
        parts = item.split(":")
        # Format can be gpu:4 or gpu:a100:4 or gpu:a100:4(S:0-1)
        raw_count = parts[-1].split("(")[0].strip()
        if raw_count.isdigit():
            total_gpus += int(raw_count)
        if len(parts) >= 3:
            gpu_types.add(parts[1].strip())

    gpu_type_str = ",".join(sorted(gpu_types)) if gpu_types else None
    return total_gpus, gpu_type_str


def read_slurm_conf_lines(filepath, visited=None):
    """Recursively reads slurm.conf and any Include files, joining backslash continuations."""
    if visited is None:
        visited = set()

    abs_path = os.path.abspath(filepath)
    if abs_path in visited or not os.path.isfile(abs_path):
        return []
    visited.add(abs_path)

    if CONFIG["debug"]:
        print(f"[DEBUG] Reading config file: {abs_path}")

    raw_lines = []
    try:
        with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
            buffer = ""
            for line in f:
                # Strip inline comments
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                if line.endswith("\\"):
                    buffer += line[:-1].strip() + " "
                else:
                    buffer += line
                    raw_lines.append(buffer.strip())
                    buffer = ""
            if buffer.strip():
                raw_lines.append(buffer.strip())
    except Exception as e:
        if CONFIG["debug"]:
            print(f"[DEBUG ERROR] Could not read {abs_path}: {e}", file=sys.stderr)
        return []

    expanded_lines = []
    base_dir = os.path.dirname(abs_path)

    for line in raw_lines:
        if line.lower().startswith("include "):
            pattern = line.split(None, 1)[1].strip().strip('"').strip("'")
            if not os.path.isabs(pattern):
                pattern = os.path.join(base_dir, pattern)
            for inc_file in sorted(glob.glob(pattern)):
                expanded_lines.extend(read_slurm_conf_lines(inc_file, visited))
        else:
            expanded_lines.append(line)

    return expanded_lines


def parse_kv_tokens(line):
    """Splits a slurm.conf line into a case-insensitive key-value dictionary."""
    kv = {}
    try:
        tokens = shlex.split(line)
    except ValueError:
        tokens = line.split()

    for tok in tokens:
        if "=" in tok:
            k, v = tok.split("=", 1)
            kv[k.lower()] = v
    return kv


def parse_slurm_conf(conf_path="/etc/slurm/slurm.conf"):
    """Parses NodeName definitions (including DEFAULT inheritance) and PartitionName mappings."""
    if not os.path.exists(conf_path):
        if CONFIG["debug"]:
            print(f"[DEBUG] {conf_path} not found; skipping direct config parse.")
        return {}, {}

    lines = read_slurm_conf_lines(conf_path)
    node_hw_map = {}
    partition_node_lists = {}

    # Track active NodeName=DEFAULT values as Slurm reads top-to-bottom
    current_defaults = {
        "sockets": 0,
        "corespersocket": 0,
        "threadspercore": 1,
        "cpus": 0,
        "realmemory": 0,
        "gres": "",
        "features": "",
    }

    for line in lines:
        lower_line = line.lower()

        if lower_line.startswith("nodename="):
            kv = parse_kv_tokens(line)
            nodename_expr = kv.get("nodename", "")
            if not nodename_expr:
                continue

            # Update active defaults when encountering NodeName=DEFAULT
            if nodename_expr.upper() == "DEFAULT":
                for key in current_defaults:
                    if key in kv:
                        current_defaults[key] = kv[key]
                continue

            # Merge current defaults with explicit keys on this NodeName line
            effective = dict(current_defaults)
            effective.update(kv)

            sockets = int(effective["sockets"]) if str(effective["sockets"]).isdigit() else 0
            cores_per_socket = int(effective["corespersocket"]) if str(effective["corespersocket"]).isdigit() else 0
            threads_per_core = int(effective["threadspercore"]) if str(effective["threadspercore"]).isdigit() else 1
            cpus = int(effective["cpus"]) if str(effective["cpus"]).isdigit() else 0
            real_memory = int(effective["realmemory"]) if str(effective["realmemory"]).isdigit() else 0

            # Derive missing topology information
            if sockets == 0 and cpus > 0 and cores_per_socket > 0:
                sockets = max(1, cpus // (cores_per_socket * threads_per_core))

            if cores_per_socket > 0 and sockets > 0:
                cores_per_node = sockets * cores_per_socket
            else:
                cores_per_node = cpus // threads_per_core if cpus > 0 else 0

            if cpus == 0 and cores_per_node > 0:
                cpus = cores_per_node * threads_per_core

            gpus, gpu_type = parse_gres_field(str(effective.get("gres", "")))

            # Combine default features and line-specific features
            raw_feat_list = [
                current_defaults.get("features", ""),
                kv.get("features") or kv.get("feature") or "",
            ]
            features = tuple(sorted({f.strip() for raw in raw_feat_list for f in raw.split(",") if f.strip()}))

            hw_spec = {
                "sockets_per_node": sockets,
                "cores_per_socket": cores_per_socket,
                "threads_per_core": threads_per_core,
                "cores_per_node": cores_per_node,
                "slurm_cpus_per_node": cpus,
                "memory_per_node_mib": real_memory,
                "gpus_per_node": gpus,
                "gpu_type": gpu_type,
                "features": list(features),
            }

            for host in expand_hostlist(nodename_expr):
                if host in node_hw_map:
                    # Preserve non-zero hardware specs if a later line only adds features
                    for k, v in hw_spec.items():
                        if k == "features":
                            node_hw_map[host]["features"] = sorted(set(node_hw_map[host]["features"]) | set(v))
                        elif v:
                            node_hw_map[host][k] = v
                else:
                    node_hw_map[host] = dict(hw_spec)

        elif lower_line.startswith("partitionname="):
            kv = parse_kv_tokens(line)
            part_name = kv.get("partitionname", "")
            nodes_expr = kv.get("nodes", "")
            if part_name and part_name.upper() != "DEFAULT":
                partition_node_lists[part_name] = nodes_expr

    return node_hw_map, partition_node_lists


def summarize_partition_hardware(node_names, node_hw_map):
    """Groups nodes in a partition by physical hardware specs (ignoring feature tags)."""
    groups = {}
    unmatched_nodes = 0

    for host in node_names:
        hw = node_hw_map.get(host)
        if not hw:
            unmatched_nodes += 1
            continue

        # Group strictly by compute hardware specs, ignoring rack/topology features
        sig = (
            hw["sockets_per_node"],
            hw["cores_per_socket"],
            hw["threads_per_core"],
            hw["cores_per_node"],
            hw["slurm_cpus_per_node"],
            hw["memory_per_node_mib"],
            hw["gpus_per_node"],
            hw["gpu_type"],
        )

        if sig not in groups:
            profile_copy = {k: v for k, v in hw.items() if k != "features"}
            profile_copy["available_features"] = set(hw.get("features", []))
            groups[sig] = {"node_count": 0, "profile": profile_copy}
        else:
            groups[sig]["profile"]["available_features"].update(hw.get("features", []))

        groups[sig]["node_count"] += 1

    # Convert feature sets back to sorted lists for JSON serialization
    for grp in groups.values():
        grp["profile"]["available_features"] = sorted(grp["profile"]["available_features"])

    group_list = sorted(groups.values(), key=lambda g: g["node_count"], reverse=True)
    is_homogeneous = len(group_list) == 1 and unmatched_nodes == 0

    return {
        "total_nodes": len(node_names),
        "is_homogeneous": is_homogeneous,
        "unmatched_nodes": unmatched_nodes,
        "node_groups": group_list,
    }


def get_user_permissions(user):
    """Queries sacctmgr to get allowed accounts, QOS names, and QOS limits.
    Falls back to parsable output on older Slurm versions.
    """
    # Try JSON output first
    assoc_data = run_json_command(["sacctmgr", "show", "assoc", "where", f"user={user}", "--json"])
    qos_data = run_json_command(["sacctmgr", "show", "qos", "--json"])

    allowed_accounts = set()
    allowed_qos = set()
    # Track allowed QOS names for partitions when JSON output unavailable
    assoc_partitions = set()

    # If JSON assoc data missing, fallback to parsable
    if not assoc_data.get("associations"):
        if CONFIG["debug"]:
            print("[WARN] sacctmgr --json unavailable, using --parsable output for associations.")
        try:
            result = subprocess.run(["sacctmgr", "show", "assoc", f"user={user}", "--parsable"], capture_output=True, text=True, check=True)
            lines = result.stdout.strip().split("\n")
            # Expect header line first
            # Determine column indices from header line for robustness
            header = lines[0].split("|")
            col_index = {name.strip().lower(): idx for idx, name in enumerate(header)}
            for line in lines[1:]:
                if not line:
                    continue
                cols = line.split("|")
                acct = cols[col_index.get('account', 1)].strip() if len(cols) > col_index.get('account', 1) else ''
                part = cols[col_index.get('partition', 3)].strip() if len(cols) > col_index.get('partition', 3) else ''
                qos = cols[col_index.get('qos', 17)].strip() if len(cols) > col_index.get('qos', 17) else ''
                        if acct:
                            allowed_accounts.add(acct)
                        if part:
                            assoc_partitions.add(part)
                        if qos:
                            allowed_qos.update(qos.split(","))
        except Exception:
            pass
    else:
        for assoc in assoc_data.get("associations", []):
            acct = assoc.get("account")
            if acct:
                allowed_accounts.add(acct)
            part = assoc.get("partition")
            if part:
                assoc_partitions.add(part)
            for q in assoc.get("qos", []):
                if q:
                    allowed_qos.add(q)

    if not allowed_qos:
        allowed_qos.add("normal")

    qos_limits = {}
    # If JSON qos data missing, leave qos_limits empty (no limits information)
    if qos_data.get("qos"):
        for q_obj in qos_data.get("qos", []):
            q_name = q_obj.get("name")
            if q_name not in allowed_qos:
                continue

            limits = q_obj.get("limits", {})
            max_wall_mins = limits.get("max", {}).get("wall_clock", {}).get("per", {}).get("job", {}).get("number", 0)
            max_jobs = (
                limits.get("max", {})
                .get("jobs", {})
                .get("active_jobs", {})
                .get("per", {})
                .get("user", {})
                .get("number", "UNLIMITED")
            )

            tres_list = limits.get("max", {}).get("tres", {}).get("per", {}).get("job", [])
            tres_limits = {}
            for t in tres_list:
                t_type = t.get("type", "")
                t_name = t.get("name", "")
                t_count = t.get("count", 0)
                label = f"{t_type}:{t_name}" if t_name else t_type
                tres_limits[label] = t_count

            qos_limits[q_name] = {
                "max_time": minutes_to_slurm_time(max_wall_mins),
                "max_active_jobs": max_jobs if max_jobs else "UNLIMITED",
                "max_tres_per_job": tres_limits,
            }

    # Ensure all allowed QOS have an entry, even if limits are unknown
    for q_name in allowed_qos:
        qos_limits.setdefault(q_name, {})
    return {
        "accounts": sorted(allowed_accounts),
        "qos": qos_limits,
        "assoc_partitions": assoc_partitions,
    }


def is_partition_accessible(part, user_accounts, assoc_partitions):
    """Checks if the user can submit to the partition based on Allow/Deny accounts."""
    part_name = part.get("name", "")
    if assoc_partitions and part_name not in assoc_partitions:
        return False

    accounts_block = part.get("accounts", {})
    allowed_raw = accounts_block.get("allowed", "ALL")
    denied_raw = accounts_block.get("deny", "")

    if denied_raw and denied_raw.upper() != "NONE":
        denied_list = [a.strip() for a in denied_raw.split(",") if a.strip()]
        if user_accounts and all(acct in denied_list for acct in user_accounts):
            return False

    if allowed_raw and allowed_raw.upper() != "ALL":
        allowed_list = [a.strip() for a in allowed_raw.split(",") if a.strip()]
        if not any(acct in allowed_list for acct in user_accounts):
            return False

    return True


def generate_formatted_profile(user, slurm_conf_path="/etc/slurm/slurm.conf"):
    partition_data = run_json_command(["scontrol", "show", "partition", "--json"])
    perms = get_user_permissions(user)
    # Parse main slurm.conf
    node_hw_map, conf_part_nodes = parse_slurm_conf(slurm_conf_path)
    files_read = [slurm_conf_path]  # track files parsed
    # Fallback for older Slurm without JSON support
    if not partition_data.get("partitions"):
        if CONFIG["debug"]:
            print("[WARN] scontrol --json unavailable, attempting plain‑text fallback.")
        # Try plain‑text scontrol output
        try:
            result = subprocess.run(["scontrol", "show", "partition", "-o"], capture_output=True, text=True, check=True)
            lines = result.stdout.strip().split("\n")
            partition_data = {"partitions": []}
            for line in lines:
                if not line or "PartitionName=" not in line:
                    continue
                # Split into key=value tokens
                tokens = shlex.split(line)
                kv = {}
                for tok in tokens:
                    if "=" in tok:
                        k, v = tok.split("=", 1)
                        kv[k.lower()] = v
                name = kv.get("partitionname")
                nodes_expr = kv.get("nodes", "")
                if name:
                    partition_data["partitions"].append({
                        "name": name,
                        "nodes": {"configured": nodes_expr},
                        "tres": kv.get("tres", ""),
                        "defaults": {},
                        "maximums": {},
                        "flags": {},
                        "qos": {},
                    })
        except Exception:
            if CONFIG["debug"]:
                print("[WARN] plain‑text scontrol failed, using slurm.conf includes.")
            partition_data = {"partitions": []}
            for part_name, nodes_expr in conf_part_nodes.items():
                partition_data["partitions"].append({
                    "name": part_name,
                    "nodes": {"configured": nodes_expr},
                    "defaults": {},
                    "maximums": {},
                    "flags": {},
                    "qos": {},
                })
    if not perms:
        if CONFIG["debug"]:
            print("[WARN] sacctmgr --json unavailable, using empty permissions.")
        perms = {"accounts": [], "qos": {}, "assoc_partitions": set()}

    # Process any include directives present in the main conf file
    include_paths = []
    try:
        with open(slurm_conf_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                if line.lower().startswith("include "):
                    inc_path = line.split(None, 1)[1].strip().strip('"').strip("'")
                    if not os.path.isabs(inc_path):
                        inc_path = os.path.join(os.path.dirname(slurm_conf_path), inc_path)
                    include_paths.append(inc_path)
    except Exception:
        pass
    for inc_path in include_paths:
        if os.path.isfile(inc_path):
            extra_node_hw, extra_part_nodes = parse_slurm_conf(inc_path)
            node_hw_map.update(extra_node_hw)
            files_read.append(inc_path)
            for part, nodes_expr in extra_part_nodes.items():
                conf_part_nodes.setdefault(part, nodes_expr)


    output_schema = {
        "files_read": files_read,
        "version": 3,
        "user": user,
        "allowed_accounts": perms["accounts"],
        "qos_limits": perms["qos"],
        "partitions": {},
    }

    for part in partition_data.get("partitions", []):
        name = part.get("name", "")
        if not name:
            continue

        if not is_partition_accessible(part, perms["accounts"], perms["assoc_partitions"]):
            continue

        # Get node list from scontrol partition JSON, falling back to slurm.conf
        nodes_expr = part.get("nodes", {}).get("configured") or conf_part_nodes.get(name, "")
        if nodes_expr.upper() == "ALL":
            part_nodes = list(node_hw_map.keys())
        else:
            part_nodes = expand_hostlist(nodes_expr)

        hw_summary = summarize_partition_hardware(part_nodes, node_hw_map)

        # Use the primary (largest) node group for default memory/CPU calculations
        primary_hw = hw_summary["node_groups"][0]["profile"] if hw_summary["node_groups"] else {}
        cores_per_node = primary_hw.get("cores_per_node", 0)
        mem_per_node_mib = primary_hw.get("memory_per_node_mib", 0)

        # --- MEMORY DEFAULTS ---
        defaults = part.get("defaults", {})
        maximums = part.get("maximums", {})
        mem_cpu_def = defaults.get("partition_memory_per_cpu", {})
        mem_node_def = defaults.get("partition_memory_per_node", {})

        per_core_mib = 0
        mem_source = "Unknown"

        if mem_cpu_def.get("set") and mem_cpu_def.get("number", 0) > 0:
            per_core_mib = mem_cpu_def["number"]
            mem_source = "DefMemPerCPU"
        elif mem_node_def.get("set") and mem_node_def.get("number", 0) > 0:
            total_node_mem = mem_node_def["number"]
            per_core_mib = total_node_mem // cores_per_node if cores_per_node > 0 else total_node_mem
            mem_source = "DefMemPerNode / cores_per_node"
        elif mem_per_node_mib > 0 and cores_per_node > 0:
            per_core_mib = mem_per_node_mib // cores_per_node
            mem_source = "slurm.conf RealMemory / cores_per_node"

        # --- LIMITS & EXCLUSIVITY ---
        oversubscribe_flags = maximums.get("oversubscribe", {}).get("flags", [])
        is_whole_node = "EXCLUSIVE" in [f.upper() for f in oversubscribe_flags] or part.get("flags", {}).get(
            "exclusive", False
        )

        max_nodes_block = maximums.get("nodes", {})
        max_nodes_str = str(max_nodes_block["number"]) if max_nodes_block.get("set") else "UNLIMITED"

        max_cpus_block = maximums.get("cpus_per_node", {})
        max_cpus_str = str(max_cpus_block["number"]) if max_cpus_block.get("set") else "UNLIMITED"

        max_time_raw = maximums.get("time", {}).get("number", 0)
        default_time_raw = defaults.get("time", {}).get("number", 0)

        part_qos_allow = part.get("qos", {}).get("allowed", "ALL")
        valid_part_qos = list(perms["qos"].keys())
        if part_qos_allow and part_qos_allow.upper() != "ALL":
            allowed_q_list = [q.strip() for q in part_qos_allow.split(",") if q.strip()]
            valid_part_qos = [q for q in valid_part_qos if q in allowed_q_list]

        output_schema["partitions"][name] = {
            "is_default": part.get("flags", {}).get("default", False),
            "allowed_qos": valid_part_qos,
            "hardware": hw_summary,
            "tres": part.get("tres", ""),
            "limits": {
                "max_nodes": max_nodes_str,
                "max_cpus_per_node": max_cpus_str,
                "max_time": minutes_to_slurm_time(max_time_raw),
                "default_time": minutes_to_slurm_time(default_time_raw),
                "whole_node_required": is_whole_node,
            },
            "memory_defaults": {"per_core_mib": per_core_mib, "source": mem_source},
        }

    return output_schema


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate Slurm profile from slurm.conf and sacctmgr.")
    parser.add_argument("user", nargs="?", default=None, help="Target Slurm username.")
    parser.add_argument("-c", "--conf", default="/etc/slurm/slurm.conf", help="Path to slurm.conf.")
    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Overwrite existing slurm_profile.json.",
    )
    parser.add_argument("-d", "--debug", action="store_true", help="Print debug trace outputs.")
    args = parser.parse_args()

    CONFIG["debug"] = args.debug
    output_filename = "slurm_profile.json"

    if os.path.exists(output_filename) and not args.force:
        print(f"Skipping: '{output_filename}' already exists. Use -f to overwrite.")
        sys.exit(0)

    target_user = args.user or subprocess.run(["whoami"], capture_output=True, text=True).stdout.strip()
    formatted_data = generate_formatted_profile(target_user, slurm_conf_path=args.conf)

    # Print read files
    if formatted_data.get("files_read"):
        print("Files read:", formatted_data["files_read"])

    with open(output_filename, "w", encoding="utf-8") as f:
        json.dump(formatted_data, f, indent=2)

    print(f"Generated '{output_filename}' with {len(formatted_data['partitions'])} accessible partition(s).")
