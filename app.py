import copy
import secrets
import logging
import ipaddress
import re
from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    jsonify,
    make_response,
)
from jinja2 import Environment, FileSystemLoader, StrictUndefined

logging.basicConfig(level=logging.WARNING)

app = Flask(__name__)
app.secret_key = secrets.token_hex(32)


def ip_prefix_to_netmask(prefix_length):
    """Converts a CIDR prefix (e.g., 24) to a subnet mask (e.g., 255.255.255.0)."""
    if not isinstance(prefix_length, int) or not (0 <= prefix_length <= 32):
        return "255.255.255.255"
    netmask = []
    for i in range(4):
        if prefix_length >= 8:
            netmask.append(255)
            prefix_length -= 8
        else:
            netmask.append(256 - (1 << (8 - prefix_length)))
            prefix_length = 0
    return ".".join(map(str, netmask))


def ip_prefix_to_wildcard(prefix):
    mask_int = (0xFFFFFFFF >> int(prefix)) & 0xFFFFFFFF
    return str(ipaddress.IPv4Address(mask_int))


config_env = Environment(
    loader=FileSystemLoader("templates/config_templates", encoding="utf-8"),
    undefined=StrictUndefined,
    lstrip_blocks=True,
    trim_blocks=True,
)
config_env.filters["ip_prefix_to_netmask"] = ip_prefix_to_netmask
config_env.filters["ip_prefix_to_wildcard"] = ip_prefix_to_wildcard


INTERFACE_RANGE_RE = re.compile(r"\d+\s*-\s*\d+$")


def is_interface_range(name):
    return bool(INTERFACE_RANGE_RE.search(name or ""))


config_env.tests["interface_range"] = is_interface_range

COMWARE_RANGE_TOKEN_RE = re.compile(r"(.*/)(\d+)-(\d+)$")


def comware_interface(name):
    normalized = re.sub(r"\s*-\s*", "-", (name or "").replace(",", " ")).split()
    tokens = []
    has_range = len(normalized) > 1
    for token in normalized:
        match = COMWARE_RANGE_TOKEN_RE.match(token)
        if match:
            prefix, first, last = match.groups()
            tokens.append(f"{prefix}{first} to {prefix}{last}")
            has_range = True
        else:
            tokens.append(token)
    keyword = "interface range" if has_range else "interface"
    return f"{keyword} {' '.join(tokens)}"


config_env.filters["comware_interface"] = comware_interface


def is_valid_ip(ip):
    try:
        ipaddress.IPv4Address(ip)
        return True
    except ValueError:
        return False


def is_valid_hostname(h):
    if is_valid_ip(h):
        return True
    if not h or len(h) > 253:
        return False
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")
    return all(
        label
        and len(label) <= 63
        and not label.startswith("-")
        and not label.endswith("-")
        and all(c in allowed for c in label)
        for label in h.split(".")
    )


def is_valid_snmp_community(community):
    if not community:
        return False
    invalid_chars = {" ", '"', "'", "\n", "\t", "\r"}
    return not any(c in community for c in invalid_chars)


def is_safe_text(text):
    return all(ord(c) >= 32 for c in text)


DEVICE_HOSTNAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")


def is_valid_device_hostname(hostname):
    return bool(DEVICE_HOSTNAME_RE.fullmatch(hostname or ""))


def is_valid_prefix(prefix):
    try:
        prefix = int(prefix)
        return 0 <= prefix <= 32
    except (TypeError, ValueError):
        return False


def is_valid_vlan_id(vlan_id):
    try:
        vlan_id = int(vlan_id)
        return 1 <= vlan_id <= 4094
    except (TypeError, ValueError):
        return False


def is_valid_vlan_list(vlan_list_str):
    if not vlan_list_str:
        return True

    clean_input = vlan_list_str.strip().lower()

    if clean_input == "all":
        return True

    parts = clean_input.split(",")
    for part in parts:
        part = part.strip()
        if not part:
            continue

        if "-" in part:
            try:
                segments = part.split("-")
                if len(segments) != 2:
                    return False

                start, end = segments
                if not (is_valid_vlan_id(start) and is_valid_vlan_id(end)):
                    return False

                if int(start) >= int(end):
                    return False
            except ValueError:
                return False
        else:
            if not is_valid_vlan_id(part):
                return False

    return True


vlans_data = []
interfaces_data = []
static_routes_data = []
port_channels_data = []
acls_data = []
config_data = {
    "hostname": "Device-Hostname",
    "snmp_community": "public",
    "ntp_server": "",
    "syslog_server": "",
    "dns_server": "8.8.8.8",
    "default_route": {"gateway": ""},
}


@app.route("/")
def index():
    return render_template(
        "index.html",
        vlans=vlans_data,
        interfaces=interfaces_data,
        config=config_data,
        static_routes=static_routes_data,
        port_channels=port_channels_data,
        acls=acls_data,
    )


def _flash_errors(errors):
    for error in errors:
        flash(error, "error")


def _read_vlan_form(form):
    return {
        "id": form.get("vlan_id", "").strip(),
        "name": form.get("vlan_name", "").strip(),
        "ip_address": form.get("ip_address", "").strip(),
        "prefix_length": form.get("prefix_length", "").strip(),
        "description": form.get("description", "").strip(),
        "helper_addresses": [
            h.strip() for h in form.get("helper_addresses", "").split(",") if h.strip()
        ],
        "no_ip_address": "no_ip_address" in form,
        "shutdown": "shutdown" in form,
    }


def _validate_vlan(raw, current_id=None):
    errors = []
    if not is_valid_vlan_id(raw["id"]):
        errors.append("Invalid VLAN ID. Must be between 1-4094.")
    elif int(raw["id"]) != current_id and any(v["id"] == int(raw["id"]) for v in vlans_data):
        errors.append("VLAN ID already exists.")
    if not raw["name"]:
        errors.append("VLAN name is required.")
    elif not is_safe_text(raw["name"]):
        errors.append("VLAN name cannot contain control characters.")
    if raw["description"] and not is_safe_text(raw["description"]):
        errors.append("Description cannot contain control characters.")
    if raw["ip_address"] and not is_valid_ip(raw["ip_address"]):
        errors.append("Invalid IP address.")
    if raw["prefix_length"] and not is_valid_prefix(raw["prefix_length"]):
        errors.append("Invalid prefix length. Must be between 0-32.")
    if bool(raw["ip_address"]) != bool(raw["prefix_length"]):
        errors.append("Both IP address and prefix length are required.")
    if raw["no_ip_address"] and (raw["ip_address"] or raw["prefix_length"]):
        errors.append("Choose either an IP address or 'No IP Address', not both.")
    if raw["no_ip_address"] and raw["helper_addresses"]:
        errors.append("DHCP helper addresses require an IP address on the VLAN interface.")
    return errors


def _build_vlan(raw):
    valid_helpers = [h for h in raw["helper_addresses"] if is_valid_ip(h)]
    invalid_helpers = [h for h in raw["helper_addresses"] if not is_valid_ip(h)]
    if invalid_helpers:
        flash(f"Invalid helper address(es) ignored: {', '.join(invalid_helpers)}", "warning")
    return {
        "id": int(raw["id"]),
        "name": raw["name"],
        "ip_address": raw["ip_address"] or None,
        "prefix_length": int(raw["prefix_length"]) if raw["prefix_length"] else None,
        "no_ip_address": raw["no_ip_address"],
        "description": raw["description"] or None,
        "helper_addresses": valid_helpers,
        "shutdown": raw["shutdown"],
    }


@app.route("/add_vlan", methods=["GET", "POST"])
def add_vlan():
    if request.method == "POST":
        raw = _read_vlan_form(request.form)
        errors = _validate_vlan(raw)
        if errors:
            _flash_errors(errors)
            return render_template("vlan_form.html", vlan=raw)

        vlan_data = _build_vlan(raw)
        vlans_data.append(vlan_data)
        flash(f"VLAN {vlan_data['id']} added successfully!", "success")
        return redirect(url_for("index"))

    return render_template("vlan_form.html")


@app.route("/edit_vlan/<int:vlan_id>", methods=["GET", "POST"])
def edit_vlan(vlan_id):
    vlan = next((v for v in vlans_data if v["id"] == vlan_id), None)
    if not vlan:
        flash("VLAN not found.", "error")
        return redirect(url_for("index"))

    if request.method == "POST":
        raw = _read_vlan_form(request.form)
        errors = _validate_vlan(raw, current_id=vlan_id)
        if errors:
            _flash_errors(errors)
            return render_template("vlan_form.html", vlan=raw, edit_mode=True)

        vlan.update(_build_vlan(raw))
        flash(f"VLAN {vlan['id']} updated successfully!", "success")
        return redirect(url_for("index"))

    return render_template("vlan_form.html", vlan=vlan, edit_mode=True)


@app.route("/delete_vlan/<int:vlan_id>")
def delete_vlan(vlan_id):
    vlan = next((v for v in vlans_data if v["id"] == vlan_id), None)
    if vlan:
        vlans_data.remove(vlan)
        flash(f"VLAN {vlan_id} deleted successfully!", "success")
    else:
        flash("VLAN not found.", "error")
    return redirect(url_for("index"))


def _read_interface_form(form, name_field):
    is_aos_cx = "is_aos_cx" in form
    return {
        "name": form.get(name_field, "").strip(),
        "is_aos_cx": is_aos_cx,
        "aos_cx_type": form.get("aos_cx_type", "non-routed") if is_aos_cx else None,
        "ip_address": form.get("ip_address", "").strip() if is_aos_cx else "",
        "prefix_length": form.get("prefix_length", "").strip() if is_aos_cx else "",
        "mode": form.get("mode", "").strip(),
        "description": form.get("description", "").strip(),
        "access_vlan": form.get("access_vlan", "").strip(),
        "voice_vlan": form.get("voice_vlan", "").strip(),
        "allowed_vlans": form.get("allowed_vlans", "").strip(),
        "portfast": "portfast" in form,
        "bpduguard": "bpduguard" in form,
        "shutdown": "shutdown" in form,
    }


def _validate_interface(raw, current_name=None):
    errors = []
    name = raw["name"]
    mode = raw["mode"]
    is_aos_cx = raw["is_aos_cx"]

    if not name:
        errors.append("Interface name is required.")
    elif not is_safe_text(name):
        errors.append("Interface name cannot contain control characters.")
    elif name != current_name and any(i["name"] == name for i in interfaces_data):
        errors.append("Interface name already exists.")
    if raw["description"] and not is_safe_text(raw["description"]):
        errors.append("Description cannot contain control characters.")

    if not is_aos_cx:
        if mode not in ["access", "trunk"]:
            errors.append("Mode must be 'access' or 'trunk'.")
    elif mode and mode not in ["access", "trunk"]:
        errors.append("Mode must be 'access', 'trunk' or empty.")

    if (not is_aos_cx or mode == "access") and raw["access_vlan"] and not is_valid_vlan_id(raw["access_vlan"]):
        errors.append("Invalid access VLAN ID.")
    if raw["voice_vlan"] and not is_valid_vlan_id(raw["voice_vlan"]):
        errors.append("Invalid voice VLAN ID.")
    if (not is_aos_cx or mode == "trunk") and raw["allowed_vlans"] and not is_valid_vlan_list(raw["allowed_vlans"]):
        errors.append("Invalid allowed VLANs format.")

    if is_aos_cx:
        if raw["aos_cx_type"] not in ["routed", "non-routed"]:
            errors.append("AOS-CX interface type must be 'routed' or 'non-routed'.")
        if raw["aos_cx_type"] == "routed":
            if not raw["ip_address"]:
                errors.append("IP address is required for AOS-CX routed interface.")
            if not raw["prefix_length"]:
                errors.append("Prefix length is required for AOS-CX routed interface.")
        if raw["ip_address"] and not is_valid_ip(raw["ip_address"]):
            errors.append("Invalid AOS-CX IP address.")
        if raw["prefix_length"] and not is_valid_prefix(raw["prefix_length"]):
            errors.append("Invalid AOS-CX prefix length. Must be between 0-32.")
    return errors


def _build_interface(raw):
    is_aos_cx = raw["is_aos_cx"]
    return {
        "name": raw["name"],
        "is_aos_cx": is_aos_cx,
        "aos_cx_type": raw["aos_cx_type"] if is_aos_cx else None,
        "ip_address": raw["ip_address"] if is_aos_cx else None,
        "prefix_length": int(raw["prefix_length"]) if is_aos_cx and raw["prefix_length"] else None,
        "mode": raw["mode"] or None,
        "description": raw["description"] or None,
        "access_vlan": int(raw["access_vlan"]) if raw["access_vlan"] else None,
        "voice_vlan": int(raw["voice_vlan"]) if raw["voice_vlan"] else None,
        "allowed_vlans": raw["allowed_vlans"] or None,
        "portfast": raw["portfast"],
        "bpduguard": raw["bpduguard"],
        "shutdown": raw["shutdown"],
    }


@app.route("/add_interface", methods=["GET", "POST"])
def add_interface():
    if request.method == "POST":
        raw = _read_interface_form(request.form, "interface_name")
        errors = _validate_interface(raw)
        if errors:
            _flash_errors(errors)
            return render_template("interface_form.html", interface=raw, vlans=vlans_data)

        interfaces_data.append(_build_interface(raw))
        flash(f"Interface {raw['name']} added successfully!", "success")
        return redirect(url_for("index"))

    return render_template("interface_form.html", vlans=vlans_data)


@app.route("/edit_interface/<path:interface_name>", methods=["GET", "POST"])
def edit_interface(interface_name):
    interface = next((i for i in interfaces_data if i["name"] == interface_name), None)
    if not interface:
        flash("Interface not found.", "error")
        return redirect(url_for("index"))

    if request.method == "POST":
        raw = _read_interface_form(request.form, "name")
        errors = _validate_interface(raw, current_name=interface_name)
        if errors:
            _flash_errors(errors)
            return render_template(
                "interface_form.html",
                interface=raw,
                vlans=vlans_data,
                edit_mode=True,
            )

        interface.update(_build_interface(raw))
        flash(f"Interface {interface['name']} updated successfully!", "success")
        return redirect(url_for("index"))

    return render_template(
        "interface_form.html", interface=interface, vlans=vlans_data, edit_mode=True
    )


@app.route("/delete_interface/<path:interface_name>")
def delete_interface(interface_name):
    interface = next((i for i in interfaces_data if i["name"] == interface_name), None)
    if interface:
        interfaces_data.remove(interface)
        flash(f"Interface {interface_name} deleted successfully!", "success")
    else:
        flash("Interface not found.", "error")
    return redirect(url_for("index"))


@app.route("/duplicate_vlan/<int:vlan_id>")
def duplicate_vlan(vlan_id):
    vlan = next((v for v in vlans_data if v["id"] == vlan_id), None)
    if not vlan:
        flash("VLAN not found.", "error")
        return redirect(url_for("index"))
    existing_ids = {v["id"] for v in vlans_data}
    new_id = vlan_id + 1
    while new_id in existing_ids and new_id <= 4094:
        new_id += 1
    if new_id > 4094:
        flash("No available VLAN ID to duplicate into.", "error")
        return redirect(url_for("index"))
    new_vlan = copy.deepcopy(vlan)
    new_vlan["id"] = new_id
    new_vlan["name"] = vlan["name"] + "-copy"
    vlans_data.append(new_vlan)
    flash(f"VLAN {vlan_id} duplicated as VLAN {new_id}.", "success")
    return redirect(url_for("edit_vlan", vlan_id=new_id))


@app.route("/duplicate_interface/<path:interface_name>")
def duplicate_interface(interface_name):
    interface = next((i for i in interfaces_data if i["name"] == interface_name), None)
    if not interface:
        flash("Interface not found.", "error")
        return redirect(url_for("index"))
    existing_names = {i["name"] for i in interfaces_data}
    new_name = interface_name + "-copy"
    counter = 1
    while new_name in existing_names:
        new_name = f"{interface_name}-copy{counter}"
        counter += 1
    new_interface = copy.deepcopy(interface)
    new_interface["name"] = new_name
    interfaces_data.append(new_interface)
    flash(f"Interface '{interface_name}' duplicated as '{new_name}'.", "success")
    return redirect(url_for("edit_interface", interface_name=new_name))


@app.route("/add_static_route", methods=["GET", "POST"])
def add_static_route():
    if request.method == "POST":
        network = request.form.get("network", "").strip()
        prefix = request.form.get("prefix", "").strip()
        gateway = request.form.get("gateway", "").strip()
        errors = []
        if not network or not is_valid_ip(network):
            errors.append("Invalid network address.")
        if not prefix or not is_valid_prefix(prefix):
            errors.append("Invalid prefix length.")
        if not gateway or not is_valid_ip(gateway):
            errors.append("Invalid gateway address.")
        if errors:
            for error in errors:
                flash(error, "error")
            return render_template("static_route_form.html")
        static_routes_data.append({
            "network": network,
            "prefix": int(prefix),
            "gateway": gateway,
        })
        flash("Static route added.", "success")
        return redirect(url_for("index"))
    return render_template("static_route_form.html")


@app.route("/delete_static_route/<int:route_idx>")
def delete_static_route(route_idx):
    if 0 <= route_idx < len(static_routes_data):
        static_routes_data.pop(route_idx)
        flash("Static route deleted.", "success")
    return redirect(url_for("index"))


@app.route("/edit_static_route/<int:route_idx>", methods=["GET", "POST"])
def edit_static_route(route_idx):
    if route_idx < 0 or route_idx >= len(static_routes_data):
        flash("Static route not found.", "error")
        return redirect(url_for("index"))
    route = static_routes_data[route_idx]
    if request.method == "POST":
        network = request.form.get("network", "").strip()
        prefix = request.form.get("prefix", "").strip()
        gateway = request.form.get("gateway", "").strip()
        errors = []
        if not network or not is_valid_ip(network):
            errors.append("Invalid network address.")
        if not prefix or not is_valid_prefix(prefix):
            errors.append("Invalid prefix length.")
        if not gateway or not is_valid_ip(gateway):
            errors.append("Invalid gateway address.")
        if errors:
            for error in errors:
                flash(error, "error")
            return render_template("static_route_form.html", route=route, route_idx=route_idx, edit_mode=True)
        static_routes_data[route_idx] = {
            "network": network,
            "prefix": int(prefix),
            "gateway": gateway,
        }
        flash("Static route updated.", "success")
        return redirect(url_for("index"))
    return render_template("static_route_form.html", route=route, route_idx=route_idx, edit_mode=True)


@app.route("/duplicate_static_route/<int:route_idx>")
def duplicate_static_route(route_idx):
    if route_idx < 0 or route_idx >= len(static_routes_data):
        flash("Static route not found.", "error")
        return redirect(url_for("index"))
    new_route = copy.deepcopy(static_routes_data[route_idx])
    static_routes_data.append(new_route)
    new_idx = len(static_routes_data) - 1
    flash("Static route duplicated.", "success")
    return redirect(url_for("edit_static_route", route_idx=new_idx))


def _read_port_channel_form(form):
    return {
        "id": form.get("pc_id", "").strip(),
        "description": form.get("description", "").strip(),
        "lacp_mode": form.get("lacp_mode", "active").strip(),
        "member_interfaces": [
            m.strip() for m in form.get("member_interfaces", "").split(",") if m.strip()
        ],
        "switchport_mode": form.get("switchport_mode", "").strip(),
        "access_vlan": form.get("access_vlan", "").strip(),
        "allowed_vlans": form.get("allowed_vlans", "").strip(),
        "shutdown": "shutdown" in form,
    }


def _validate_port_channel(raw, check_id=True):
    errors = []
    if check_id:
        try:
            pc_id = int(raw["id"])
            if not (1 <= pc_id <= 999):
                errors.append("Port-channel ID must be between 1 and 999.")
            elif any(p["id"] == pc_id for p in port_channels_data):
                errors.append("Port-channel ID already exists.")
        except ValueError:
            errors.append("Port-channel ID is required and must be a number.")
    if raw["description"] and not is_safe_text(raw["description"]):
        errors.append("Description cannot contain control characters.")
    members = raw["member_interfaces"]
    if not members:
        errors.append("At least one member interface is required.")
    elif any(not is_safe_text(m) for m in members):
        errors.append("Member interface names cannot contain control characters.")
    elif len(members) != len(set(members)):
        errors.append("Duplicate member interfaces are not allowed.")
    if raw["switchport_mode"] not in ["access", "trunk"]:
        errors.append("Mode must be 'access' or 'trunk'.")
    if raw["lacp_mode"] not in ["active", "passive", "on"]:
        errors.append("Invalid LACP mode.")
    if raw["switchport_mode"] == "access" and raw["access_vlan"] and not is_valid_vlan_id(raw["access_vlan"]):
        errors.append("Invalid access VLAN ID.")
    if raw["switchport_mode"] == "trunk" and raw["allowed_vlans"] and not is_valid_vlan_list(raw["allowed_vlans"]):
        errors.append("Invalid allowed VLANs format.")
    return errors


def _build_port_channel(raw):
    return {
        "description": raw["description"] or None,
        "lacp_mode": raw["lacp_mode"],
        "member_interfaces": raw["member_interfaces"],
        "switchport_mode": raw["switchport_mode"],
        "access_vlan": int(raw["access_vlan"]) if raw["access_vlan"] else None,
        "allowed_vlans": raw["allowed_vlans"] or None,
        "shutdown": raw["shutdown"],
    }


@app.route("/add_port_channel", methods=["GET", "POST"])
def add_port_channel():
    if request.method == "POST":
        raw = _read_port_channel_form(request.form)
        errors = _validate_port_channel(raw)
        if errors:
            _flash_errors(errors)
            return render_template("port_channel_form.html", pc=raw, vlans=vlans_data)
        pc_id = int(raw["id"])
        port_channels_data.append({"id": pc_id, **_build_port_channel(raw)})
        flash(f"Port-channel {pc_id} added successfully!", "success")
        return redirect(url_for("index"))
    return render_template("port_channel_form.html", vlans=vlans_data)


@app.route("/edit_port_channel/<int:pc_id>", methods=["GET", "POST"])
def edit_port_channel(pc_id):
    pc = next((p for p in port_channels_data if p["id"] == pc_id), None)
    if not pc:
        flash("Port-channel not found.", "error")
        return redirect(url_for("index"))
    if request.method == "POST":
        raw = _read_port_channel_form(request.form)
        raw["id"] = pc_id
        errors = _validate_port_channel(raw, check_id=False)
        if errors:
            _flash_errors(errors)
            return render_template("port_channel_form.html", pc=raw, vlans=vlans_data, edit_mode=True)
        pc.update(_build_port_channel(raw))
        flash(f"Port-channel {pc_id} updated successfully!", "success")
        return redirect(url_for("index"))
    return render_template("port_channel_form.html", pc=pc, vlans=vlans_data, edit_mode=True)


@app.route("/delete_port_channel/<int:pc_id>")
def delete_port_channel(pc_id):
    pc = next((p for p in port_channels_data if p["id"] == pc_id), None)
    if pc:
        port_channels_data.remove(pc)
        flash(f"Port-channel {pc_id} deleted.", "success")
    else:
        flash("Port-channel not found.", "error")
    return redirect(url_for("index"))


def _parse_int(raw):
    try:
        return int(raw)
    except ValueError:
        return None


def _parse_acl_entries(form, acl_type):
    entries = []
    i = 0
    while f"entry_action_{i}" in form:
        action = form.get(f"entry_action_{i}", "").strip()
        if not action:
            i += 1
            continue
        sequence_raw = form.get(f"entry_sequence_{i}", "").strip()
        sequence = _parse_int(sequence_raw) if sequence_raw else None
        source_prefix_raw = form.get(f"entry_source_prefix_{i}", "").strip()
        dest_prefix_raw = form.get(f"entry_dest_prefix_{i}", "").strip()
        entry = {
            "sequence": sequence if sequence is not None else (sequence_raw or None),
            "action": action,
            "protocol": form.get(f"entry_protocol_{i}", "ip").strip() or "ip",
            "source_type": form.get(f"entry_source_type_{i}", "any").strip(),
            "source": form.get(f"entry_source_{i}", "").strip() or None,
            "source_prefix": _parse_int(source_prefix_raw) if source_prefix_raw else None,
            "dest_type": form.get(f"entry_dest_type_{i}", "any").strip(),
            "dest": form.get(f"entry_dest_{i}", "").strip() or None,
            "dest_prefix": _parse_int(dest_prefix_raw) if dest_prefix_raw else None,
            "remark": form.get(f"entry_remark_{i}", "").strip() or None,
        }
        if entry["source_type"] == "any":
            entry["source"] = None
        if entry["source_type"] != "network":
            entry["source_prefix"] = None
        if acl_type == "standard":
            entry.update({"protocol": "ip", "dest_type": "any", "dest": None, "dest_prefix": None})
        else:
            if entry["dest_type"] == "any":
                entry["dest"] = None
            if entry["dest_type"] != "network":
                entry["dest_prefix"] = None
        entries.append(entry)
        i += 1
    return entries


def _read_acl_form(form):
    acl_type = form.get("type", "").strip()
    apply_interface = form.get("apply_interface", "").strip()
    apply_direction = form.get("apply_direction", "inbound").strip()
    return {
        "name": form.get("name", "").strip(),
        "type": acl_type,
        "description": form.get("description", "").strip() or None,
        "apply_interface": apply_interface or None,
        "apply_direction": apply_direction if apply_interface else None,
        "entries": _parse_acl_entries(form, acl_type),
    }


def acl_description_seq(acl):
    sequenced = [e for e in acl["entries"] if isinstance(e["sequence"], int)]
    if not acl["description"] or not sequenced:
        return None
    first = min(sequenced, key=lambda e: e["sequence"])
    return first["sequence"] - (2 if first["remark"] else 1)


config_env.globals["acl_description_seq"] = acl_description_seq


def _validate_remark_sequences(acl):
    errors = []
    used = {e["sequence"] for e in acl["entries"]}
    for e in acl["entries"]:
        if not e["remark"]:
            continue
        remark_seq = e["sequence"] - 1
        if remark_seq < 1 or remark_seq in used:
            errors.append(
                f"Entry with sequence {e['sequence']}: its remark needs the free sequence "
                f"{remark_seq} (NX-OS numbers remarks). Leave a gap before this entry."
            )
        used.add(remark_seq)
    description_seq = acl_description_seq(acl)
    if description_seq is not None and (description_seq < 1 or description_seq in used):
        errors.append(
            f"ACL description needs the free sequence {description_seq} before the first entry "
            "(NX-OS numbers remarks). Increase the first sequence number."
        )
    return errors


def _validate_acl(acl, current_name=None):
    errors = []
    name = acl["name"]

    if not name:
        errors.append("ACL name is required.")
    elif " " in name:
        errors.append("ACL name cannot contain spaces.")
    elif not is_safe_text(name):
        errors.append("ACL name cannot contain control characters.")
    elif name != current_name and _find_acl(name):
        errors.append(f"ACL name '{name}' already exists.")
    if acl["type"] not in ["standard", "extended"]:
        errors.append("ACL type must be 'standard' or 'extended'.")
    if acl["description"] and not is_safe_text(acl["description"]):
        errors.append("ACL description cannot contain control characters.")
    if acl["apply_interface"] and not is_safe_text(acl["apply_interface"]):
        errors.append("Apply interface cannot contain control characters.")
    if acl["apply_direction"] and acl["apply_direction"] not in ["inbound", "outbound"]:
        errors.append("Direction must be 'inbound' or 'outbound'.")

    entries = acl["entries"]
    if not entries:
        errors.append("At least one ACL entry is required.")
    else:
        if any(isinstance(e["sequence"], str) for e in entries):
            errors.append("Sequence numbers must be whole numbers.")
        has_seq = [e["sequence"] is not None for e in entries]
        if any(has_seq) and not all(has_seq):
            errors.append("Sequence numbers must be defined for all entries or for none.")
        seq_values = [e["sequence"] for e in entries if isinstance(e["sequence"], int)]
        if len(seq_values) != len(set(seq_values)):
            errors.append("Duplicate sequence numbers are not allowed.")
        if any(not (1 <= s <= 4294967295) for s in seq_values):
            errors.append("Sequence numbers must be between 1 and 4294967295.")
        elif seq_values and len(seq_values) == len(entries) == len(set(seq_values)):
            errors.extend(_validate_remark_sequences(acl))
        entry_signatures = [
            (e["action"], e["protocol"], e["source_type"], e["source"], e["source_prefix"],
             e["dest_type"], e["dest"], e["dest_prefix"])
            for e in entries
        ]
        if len(entry_signatures) != len(set(entry_signatures)):
            errors.append("Duplicate entries are not allowed within the same ACL.")
    for i, entry in enumerate(entries):
        if entry["action"] not in ["permit", "deny"]:
            errors.append(f"Entry {i+1}: action must be 'permit' or 'deny'.")
        if entry["remark"] and not is_safe_text(entry["remark"]):
            errors.append(f"Entry {i+1}: remark cannot contain control characters.")
        if entry["source_type"] == "network":
            if not entry["source"] or not is_valid_ip(entry["source"]):
                errors.append(f"Entry {i+1}: invalid source network address.")
            if not is_valid_prefix(entry["source_prefix"]):
                errors.append(f"Entry {i+1}: invalid source prefix length.")
        elif entry["source_type"] == "host":
            if not entry["source"] or not is_valid_ip(entry["source"]):
                errors.append(f"Entry {i+1}: invalid source host address.")
        if acl["type"] == "extended":
            if entry["dest_type"] == "network":
                if not entry["dest"] or not is_valid_ip(entry["dest"]):
                    errors.append(f"Entry {i+1}: invalid destination network address.")
                if not is_valid_prefix(entry["dest_prefix"]):
                    errors.append(f"Entry {i+1}: invalid destination prefix length.")
            elif entry["dest_type"] == "host":
                if not entry["dest"] or not is_valid_ip(entry["dest"]):
                    errors.append(f"Entry {i+1}: invalid destination host address.")
    return errors


def _find_acl(name):
    return next((a for a in acls_data if a["name"] == name), None)


@app.route("/add_acl", methods=["GET", "POST"])
def add_acl():
    if request.method == "POST":
        acl = _read_acl_form(request.form)
        errors = _validate_acl(acl)
        if errors:
            _flash_errors(errors)
            return render_template("acl_form.html", acl=acl)
        acls_data.append(acl)
        flash(f"ACL '{acl['name']}' added successfully!", "success")
        return redirect(url_for("index"))
    return render_template("acl_form.html")


@app.route("/edit_acl/<path:name>", methods=["GET", "POST"])
def edit_acl(name):
    acl = _find_acl(name)
    if not acl:
        flash("ACL not found.", "error")
        return redirect(url_for("index"))
    if request.method == "POST":
        new_acl = _read_acl_form(request.form)
        errors = _validate_acl(new_acl, current_name=name)
        if errors:
            _flash_errors(errors)
            return render_template("acl_form.html", acl=new_acl, edit_mode=True)
        acl.update(new_acl)
        flash(f"ACL '{acl['name']}' updated successfully!", "success")
        return redirect(url_for("index"))
    return render_template("acl_form.html", acl=acl, edit_mode=True)


@app.route("/delete_acl/<path:name>", methods=["POST"])
def delete_acl(name):
    acl = _find_acl(name)
    if acl:
        acls_data.remove(acl)
        flash(f"ACL '{name}' deleted.", "success")
    else:
        flash("ACL not found.", "error")
    return redirect(url_for("index"))


@app.route("/duplicate_acl/<path:name>", methods=["POST"])
def duplicate_acl(name):
    acl = _find_acl(name)
    if not acl:
        flash("ACL not found.", "error")
        return redirect(url_for("index"))
    new_acl = copy.deepcopy(acl)
    existing_names = {a["name"] for a in acls_data}
    new_name = name + "-copy"
    counter = 1
    while new_name in existing_names:
        new_name = f"{name}-copy{counter}"
        counter += 1
    new_acl["name"] = new_name
    acls_data.append(new_acl)
    flash(f"ACL '{name}' duplicated as '{new_name}'.", "success")
    return redirect(url_for("edit_acl", name=new_name))


@app.route("/update_config", methods=["POST"])
def update_config():
    hostname = request.form.get("hostname", "").strip()
    snmp_community = request.form.get("snmp_community", "").strip()
    ntp_server = request.form.get("ntp_server", "").strip()
    syslog_server = request.form.get("syslog_server", "").strip()
    dns_server = request.form.get("dns_server", "").strip()
    gateway = request.form.get("gateway", "").strip()

    errors = []

    if not hostname:
        errors.append("Hostname is required.")
    elif not is_valid_device_hostname(hostname):
        errors.append(
            "Invalid hostname. Use up to 63 letters, numbers, '-', '_' or '.', "
            "starting with a letter or number, without spaces."
        )

    if snmp_community and not is_valid_snmp_community(snmp_community):
        errors.append("SNMP community must not contain spaces or quotes.")

    if ntp_server and not is_valid_hostname(ntp_server):
        errors.append("Invalid NTP server address.")

    if syslog_server and not is_valid_hostname(syslog_server):
        errors.append("Invalid Syslog server address.")

    if dns_server and not is_valid_ip(dns_server):
        errors.append("Invalid DNS server IP address.")

    if gateway and not is_valid_ip(gateway):
        errors.append("Invalid default gateway IP address.")

    if errors:
        for error in errors:
            flash(error, "error")
        return redirect(url_for("index"))

    config_data["hostname"] = hostname
    config_data["snmp_community"] = snmp_community
    config_data["ntp_server"] = ntp_server
    config_data["syslog_server"] = syslog_server
    config_data["dns_server"] = dns_server
    config_data["default_route"]["gateway"] = gateway

    flash("Configuration updated successfully!", "success")
    return redirect(url_for("index"))


@app.route("/generate_config/<platform>")
def generate_config(platform):
    if platform not in ["ios_xe", "nx_os", "hpe_aruba", "aos_cx"]:
        flash("Invalid platform selected.", "error")
        return redirect(url_for("index"))

    try:
        template = config_env.get_template(f"{platform}_config.j2")

        template_data = {
            "hostname": config_data["hostname"],
            "snmp_community": config_data.get("snmp_community", ""),
            "ntp_server": config_data.get("ntp_server", ""),
            "syslog_server": config_data.get("syslog_server", ""),
            "dns_server": config_data.get("dns_server", ""),
            "vlans": vlans_data,
            "interfaces": interfaces_data,
            "static_routes": static_routes_data,
            "port_channels": port_channels_data,
            "default_route": config_data["default_route"]
            if config_data["default_route"]["gateway"]
            else None,
        }

        config_output = template.render(**template_data)

        if acls_data:
            acl_template = config_env.get_template(f"acl/{platform}_acl.j2")
            config_output += "\n" + acl_template.render(acls=acls_data)

        response = make_response(config_output)
        response.headers["Content-Type"] = "text/plain"
        response.headers["Content-Disposition"] = (
            f'attachment; filename="{config_data["hostname"]}_{platform}_config.txt"'
        )

        return response

    except Exception as e:
        flash(f"Error generating configuration: {str(e)}", "error")
        return redirect(url_for("index"))


@app.route("/preview_config/<platform>")
def preview_config(platform):
    if platform not in ["ios_xe", "nx_os", "hpe_aruba", "aos_cx"]:
        return jsonify({"error": "Invalid platform selected."}), 400

    try:
        template = config_env.get_template(f"{platform}_config.j2")

        template_data = {
            "hostname": config_data["hostname"],
            "snmp_community": config_data.get("snmp_community", ""),
            "ntp_server": config_data.get("ntp_server", ""),
            "syslog_server": config_data.get("syslog_server", ""),
            "dns_server": config_data.get("dns_server", ""),
            "vlans": vlans_data,
            "interfaces": interfaces_data,
            "static_routes": static_routes_data,
            "port_channels": port_channels_data,
            "default_route": config_data["default_route"]
            if config_data["default_route"]["gateway"]
            else None,
        }

        config_output = template.render(**template_data)

        if acls_data:
            acl_template = config_env.get_template(f"acl/{platform}_acl.j2")
            config_output += "\n" + acl_template.render(acls=acls_data)

        return jsonify({"config": config_output})

    except Exception as e:
        return jsonify({"error": f"Error generating configuration: {str(e)}"}), 500
