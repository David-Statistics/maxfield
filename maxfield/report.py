#! /usr/bin/env python
# -*- coding: utf-8 -*-
"""
Ingress Maxfield - report.py

Generates self-contained HTML and Markdown operation reports from a solved
Maxfield Plan.
"""

import base64
import hashlib
import json
import math
from datetime import datetime

from . import geometry
from .osm_routing import latlon_to_world_px

_AP_PER_PORTAL = 1750
_AP_PER_LINK = 313
_AP_PER_FIELD = 1250
_SVG_SIZE = 640.0
_SVG_PAD = 58.0


def _format_duration(seconds):
    """Format an integer number of seconds as MM:SS or H:MM:SS."""
    total_sec = int(max(0, round(seconds)))
    hrs = total_sec // 3600
    mins = (total_sec % 3600) // 60
    secs = total_sec % 60
    if hrs > 0:
        return "{0:d}:{1:02d}:{2:02d}".format(hrs, mins, secs)
    return "{0:02d}:{1:02d}".format(mins, secs)


def _format_distance(meters):
    """Format a distance in meters cleanly."""
    m = int(round(meters))
    if m >= 1000:
        return "{0:.2f} km".format(m / 1000.0)
    return "{0:d} m".format(m)


def _compute_svg_coords_and_routes(plan, has_google_map, osm_map_bg=None):
    """
    Convert plan.portals_mer and any plan.route_geometries into (640 x 640)
    SVG coordinates with top-left origin.
    """
    coords = []
    route_svg_by_leg = {}
    mer = plan.portals_mer
    raw_routes = getattr(plan, "route_geometries", None) or {}

    if osm_map_bg is not None and not has_google_map:
        zoom = osm_map_bg["zoom"]
        x_min_w = osm_map_bg["x_min_w"]
        y_min_w = osm_map_bg["y_min_w"]
        crop_px = float(osm_map_bg["crop_px"])
        svg_sz = float(osm_map_bg["svg_size"])
        for p in plan.portals:
            wx, wy = latlon_to_world_px(p["lat"], p["lon"], zoom)
            sx = (wx - x_min_w) / crop_px * svg_sz
            sy = (wy - y_min_w) / crop_px * svg_sz
            coords.append((float(sx), float(sy)))
        for leg_key, lat_lon_pts in raw_routes.items():
            if not lat_lon_pts:
                continue
            pts_out = []
            for pt in lat_lon_pts:
                if len(pt) < 2:
                    continue
                wx, wy = latlon_to_world_px(pt[0], pt[1], zoom)
                sx = (wx - x_min_w) / crop_px * svg_sz
                sy = (wy - y_min_w) / crop_px * svg_sz
                pts_out.append([round(float(sx), 2), round(float(sy), 2)])
            if pts_out:
                route_svg_by_leg[leg_key] = pts_out
        return coords, route_svg_by_leg

    # Project route polylines into the same Web Mercator coordinate frame
    projected_routes = {}
    for leg_key, lat_lon_pts in raw_routes.items():
        if not lat_lon_pts:
            continue
        mer_pts = geometry.web_mercator_project_points(
            lat_lon_pts, plan.LL_center[0], plan.LL_center[1], plan.zoom
        )
        projected_routes[leg_key] = mer_pts

    if has_google_map:
        for i in range(len(plan.portals)):
            x = float(mer[i, 0])
            y = _SVG_SIZE - float(mer[i, 1])
            coords.append((x, y))
        for leg_key, mer_pts in projected_routes.items():
            route_svg_by_leg[leg_key] = [
                [round(float(mx), 2), round(_SVG_SIZE - float(my), 2)]
                for mx, my in mer_pts
            ]
        return coords, route_svg_by_leg

    if len(plan.portals) == 0:
        return coords, route_svg_by_leg

    xs = [float(mer[i, 0]) for i in range(len(plan.portals))]
    ys = [float(mer[i, 1]) for i in range(len(plan.portals))]
    for mer_pts in projected_routes.values():
        for mx, my in mer_pts:
            xs.append(float(mx))
            ys.append(float(my))

    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    span = max(xmax - xmin, ymax - ymin, 1e-6)
    scale = (_SVG_SIZE - 2.0 * _SVG_PAD) / span
    cx = (xmin + xmax) / 2.0
    cy = (ymin + ymax) / 2.0
    for i in range(len(plan.portals)):
        sx = (_SVG_SIZE / 2.0) + (float(mer[i, 0]) - cx) * scale
        sy = (_SVG_SIZE / 2.0) - (float(mer[i, 1]) - cy) * scale
        coords.append((float(sx), float(sy)))
    for leg_key, mer_pts in projected_routes.items():
        route_svg_by_leg[leg_key] = [
            [
                round((_SVG_SIZE / 2.0) + (float(mx) - cx) * scale, 2),
                round((_SVG_SIZE / 2.0) - (float(my) - cy) * scale, 2),
            ]
            for mx, my in mer_pts
        ]
    return coords, route_svg_by_leg


def _compute_scale_bar(plan, svg_coords):
    """
    Compute an accurate metric scale bar for the 640x640 SVG viewport.
    Returns None if fewer than 2 distinct portals exist.
    """
    n = len(svg_coords)
    if n < 2:
        return None

    best_px_per_m = None
    best_px = -1.0
    for i in range(n):
        for j in range(i + 1, n):
            dist_m = float(plan.portals_dists[i, j])
            if dist_m <= 0.0:
                continue
            dx = svg_coords[j][0] - svg_coords[i][0]
            dy = svg_coords[j][1] - svg_coords[i][1]
            dist_px = math.hypot(dx, dy)
            if dist_px > best_px:
                best_px = dist_px
                best_px_per_m = dist_px / dist_m

    if best_px_per_m is None or best_px_per_m <= 0.0:
        return None

    candidates = [10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 5000, 10000]
    chosen_m = None
    for m in candidates:
        px = m * best_px_per_m
        if 60.0 <= px <= 150.0:
            chosen_m = m
            break
    if chosen_m is None:
        chosen_m = min(candidates, key=lambda m: abs(m * best_px_per_m - 100.0))

    pixels = float(chosen_m * best_px_per_m)
    pixels = max(24.0, min(220.0, pixels))
    label = "{0:d} km".format(chosen_m // 1000) if chosen_m >= 1000 else "{0:d} m".format(chosen_m)
    return {
        "pixels": round(pixels, 2),
        "meters": int(chosen_m),
        "label": label,
    }


def _compute_label_offsets(plan, svg_coords):
    """
    Compute label offset (dx, dy, text_anchor) away from the nearest neighbor
    portal in SVG space so portal numbers avoid overlaps.
    """
    n = len(svg_coords)
    offsets = []
    for i in range(n):
        if n <= 1:
            offsets.append((0.0, -14.0, "middle"))
            continue
        nearest = None
        min_d = float("inf")
        for j in range(n):
            if i == j:
                continue
            d = float(plan.portals_dists[i, j])
            if d < min_d:
                min_d = d
                nearest = j
        if nearest is None:
            offsets.append((0.0, -14.0, "middle"))
            continue
        vx = svg_coords[i][0] - svg_coords[nearest][0]
        vy = svg_coords[i][1] - svg_coords[nearest][1]
        norm = math.hypot(vx, vy)
        if norm < 1e-6:
            dx, dy = 0.0, -14.0
        else:
            dx = (vx / norm) * 15.0
            dy = (vy / norm) * 15.0
        if dx > 5.0:
            anchor = "start"
        elif dx < -5.0:
            anchor = "end"
        else:
            anchor = "middle"
        # Slight vertical adjustment for svg baseline alignment
        offsets.append((round(dx, 2), round(dy + 4.0, 2), anchor))
    return offsets


def build_plan_data(
    plan, plan_name=None, res_colors=False, google_map_png_bytes=None, osm_map_bg=None
):
    """
    Extract a pure-Python JSON-serializable summary of a solved Maxfield Plan.
    """
    title = str(plan_name) if plan_name else "Ingress Maxfield Plan"
    res_flag = bool(res_colors)
    accent = "#00a8ff" if res_flag else "#00d964"
    faction = "Resistance" if res_flag else "Enlightened"

    has_gmap = google_map_png_bytes is not None
    google_map_data_uri = (
        "data:image/png;base64," + base64.b64encode(google_map_png_bytes).decode("ascii")
        if has_gmap
        else None
    )
    if has_gmap:
        map_bg_source = "google"
        map_bg_data_uri = google_map_data_uri
        map_bg_attribution = None
    elif osm_map_bg is not None and osm_map_bg.get("png_bytes"):
        map_bg_source = "osm"
        map_bg_data_uri = (
            "data:image/png;base64,"
            + base64.b64encode(osm_map_bg["png_bytes"]).decode("ascii")
        )
        map_bg_attribution = osm_map_bg.get("attribution", "© OpenStreetMap contributors")
    else:
        map_bg_source = None
        map_bg_data_uri = None
        map_bg_attribution = None

    svg_coords, route_svg_by_leg = _compute_svg_coords_and_routes(
        plan, has_gmap, osm_map_bg=osm_map_bg
    )
    scale_bar = _compute_scale_bar(plan, svg_coords)
    label_offsets = _compute_label_offsets(plan, svg_coords)

    routing_used = str(getattr(plan, "routing_used", "straight"))
    travel_mode = str(getattr(plan, "travel_mode", "walk"))
    if routing_used == "osm":
        travel_mode_label = "Driving (OSM)" if travel_mode == "drive" else "Walking (OSM)"
    else:
        travel_mode_label = (
            "Driving (Straight-line)" if travel_mode == "drive" else "Walking (Straight-line)"
        )
    travel_dists = getattr(plan, "travel_dists", plan.portals_dists)
    travel_times = getattr(plan, "travel_times", plan.portals_dists)
    snap_dists = getattr(plan, "portal_snap_dists", [None] * len(plan.portals))
    unreachable_pairs = getattr(plan, "unreachable_pairs", set())
    gmaps_travel_mode = "driving" if travel_mode == "drive" else "walking"

    raw_assignments = list(plan.assignments) if plan.assignments else []
    indexed_assignments = list(enumerate(raw_assignments))
    indexed_assignments.sort(key=lambda item: (int(item[1]["arrive"]), item[0]))

    ap_portals = int(len(plan.portals) * _AP_PER_PORTAL)
    cum_links = 0
    cum_fields = 0
    cum_ap = ap_portals

    agent_last_pos = {}
    agent_walk_totals = {a: 0 for a in range(1, int(plan.num_agents) + 1)}
    agent_link_counts = {a: 0 for a in range(1, int(plan.num_agents) + 1)}
    agent_field_counts = {a: 0 for a in range(1, int(plan.num_agents) + 1)}
    agent_max_depart = {a: 0 for a in range(1, int(plan.num_agents) + 1)}

    steps = []
    first_origin_idx = {}
    first_dest_idx = {}

    for step_idx, (_, ass) in enumerate(indexed_assignments):
        link_num = step_idx + 1
        agent = int(ass["agent"]) + 1
        origin = int(ass["location"])
        dest = int(ass["link"])
        arrive = int(ass["arrive"])
        depart = int(ass["depart"])

        if origin not in first_origin_idx:
            first_origin_idx[origin] = step_idx
        if dest not in first_dest_idx:
            first_dest_idx[dest] = step_idx

        prev_loc = agent_last_pos.get(agent)
        if prev_loc is not None and prev_loc != origin:
            walk_from = int(prev_loc)
            walk_dist_m = int(travel_dists[prev_loc, origin])
            travel_time_s = int(travel_times[prev_loc, origin])
            unreachable = (prev_loc, origin) in unreachable_pairs
            route_svg_points = route_svg_by_leg.get((prev_loc, origin))
            p_from = plan.portals[prev_loc]
            p_to = plan.portals[origin]
            directions_url = (
                "https://www.google.com/maps/dir/?api=1"
                "&origin={0},{1}&destination={2},{3}&travelmode={4}"
            ).format(
                float(p_from["lat"]),
                float(p_from["lon"]),
                float(p_to["lat"]),
                float(p_to["lon"]),
                gmaps_travel_mode,
            )
        else:
            walk_from = None
            walk_dist_m = 0
            travel_time_s = 0
            unreachable = False
            route_svg_points = None
            directions_url = None
        agent_last_pos[agent] = origin

        edge_fields = plan.graph.edges[(origin, dest)]["fields"]
        fields_list = [[int(p) for p in fld] for fld in edge_fields]
        fields_created = len(fields_list)
        ap_gained = _AP_PER_LINK + fields_created * _AP_PER_FIELD

        cum_links += 1
        cum_fields += fields_created
        cum_ap += ap_gained

        agent_walk_totals[agent] = agent_walk_totals.get(agent, 0) + walk_dist_m
        agent_link_counts[agent] = agent_link_counts.get(agent, 0) + 1
        agent_field_counts[agent] = agent_field_counts.get(agent, 0) + fields_created
        if depart > agent_max_depart.get(agent, 0):
            agent_max_depart[agent] = depart

        steps.append(
            {
                "link_num": int(link_num),
                "agent": int(agent),
                "origin": int(origin),
                "origin_name": str(plan.portals[origin]["name"]),
                "dest": int(dest),
                "dest_name": str(plan.portals[dest]["name"]),
                "arrive": int(arrive),
                "depart": int(depart),
                "arrive_fmt": _format_duration(arrive),
                "walk_from": walk_from,
                "walk_dist_m": int(walk_dist_m),
                "travel_time_s": int(travel_time_s),
                "unreachable": bool(unreachable),
                "route_svg_points": route_svg_points,
                "directions_url": directions_url,
                "fields": fields_list,
                "fields_created": int(fields_created),
                "ap_gained": int(ap_gained),
                "cum_links": int(cum_links),
                "cum_fields": int(cum_fields),
                "cum_ap": int(cum_ap),
            }
        )

    portals_data = []
    total_keys_needed = 0
    total_keys_have = 0
    total_keys_remaining = 0

    for i, p in enumerate(plan.portals):
        lat = float(p["lat"])
        lon = float(p["lon"])
        keys_needed = int(plan.graph.in_degree(i))
        keys_have = int(p["keys"])
        keys_remaining = int(max(0, keys_needed - keys_have))
        outgoing_links = int(plan.graph.out_degree(i))

        total_keys_needed += keys_needed
        total_keys_have += keys_have
        total_keys_remaining += keys_remaining

        in_orig = i in first_origin_idx
        in_dest = i in first_dest_idx
        if (in_dest and in_orig and first_dest_idx[i] < first_origin_idx[i]) or (
            in_dest and not in_orig
        ):
            first_link_type = "incoming"
        elif (in_dest and in_orig and first_origin_idx[i] < first_dest_idx[i]) or (
            in_orig and not in_dest
        ):
            first_link_type = "outgoing"
        else:
            first_link_type = "none"

        sx, sy = svg_coords[i]
        ldx, ldy, lanchor = label_offsets[i]
        raw_snap = snap_dists[i] if i < len(snap_dists) else None
        snap_dist_m = round(float(raw_snap), 1) if raw_snap is not None else None
        off_road_warning = bool(
            travel_mode == "drive" and snap_dist_m is not None and snap_dist_m > 40.0
        )
        portals_data.append(
            {
                "id": int(i),
                "name": str(p["name"]),
                "lat": lat,
                "lon": lon,
                "svg_x": round(sx, 2),
                "svg_y": round(sy, 2),
                "label_dx": ldx,
                "label_dy": ldy,
                "label_anchor": lanchor,
                "sbul": bool(p["sbul"]),
                "snap_dist_m": snap_dist_m,
                "off_road_warning": off_road_warning,
                "keys_needed": keys_needed,
                "keys_have": keys_have,
                "keys_remaining": keys_remaining,
                "outgoing_links": outgoing_links,
                "first_link_type": first_link_type,
                "intel_url": "https://intel.ingress.com/?pll={0},{1}".format(lat, lon),
                "gmaps_url": "https://www.google.com/maps/search/?api=1&query={0},{1}".format(
                    lat, lon
                ),
            }
        )

    # Build per-agent breakdown and grouped stops
    agents_data = []
    for agent_num in range(1, int(plan.num_agents) + 1):
        agent_steps = [s for s in steps if s["agent"] == agent_num]
        start_portal = agent_steps[0]["origin"] if agent_steps else None

        dest_ids = [s["dest"] for s in agent_steps]
        keys_list = []
        for i in range(len(plan.portals)):
            cnt = dest_ids.count(i)
            if cnt > 0:
                keys_list.append(
                    {
                        "portal_id": int(i),
                        "portal_name": str(plan.portals[i]["name"]),
                        "needed": int(cnt),
                    }
                )

        agent_stops = []
        for s in agent_steps:
            if agent_stops and agent_stops[-1]["portal_id"] == s["origin"]:
                agent_stops[-1]["links"].append(int(s["link_num"]))
            else:
                agent_stops.append(
                    {
                        "stop_num": len(agent_stops) + 1,
                        "portal_id": int(s["origin"]),
                        "portal_name": str(s["origin_name"]),
                        "walk_from": s["walk_from"],
                        "walk_dist_m": int(s["walk_dist_m"]),
                        "arrive_fmt": str(s["arrive_fmt"]),
                        "links": [int(s["link_num"])],
                    }
                )

        agents_data.append(
            {
                "agent": int(agent_num),
                "start_portal": start_portal,
                "num_links": int(agent_link_counts.get(agent_num, 0)),
                "num_fields": int(agent_field_counts.get(agent_num, 0)),
                "walk_dist_m": int(agent_walk_totals.get(agent_num, 0)),
                "duration_sec": int(agent_max_depart.get(agent_num, 0)),
                "keys": keys_list,
                "stops": agent_stops,
            }
        )

    # Global grouped stops preserving step execution order
    grouped_stops = []
    for s in steps:
        if (
            grouped_stops
            and grouped_stops[-1]["agent"] == s["agent"]
            and grouped_stops[-1]["portal_id"] == s["origin"]
        ):
            grouped_stops[-1]["links"].append(int(s["link_num"]))
        else:
            grouped_stops.append(
                {
                    "stop_num": len(grouped_stops) + 1,
                    "agent": int(s["agent"]),
                    "portal_id": int(s["origin"]),
                    "portal_name": str(s["origin_name"]),
                    "walk_from": s["walk_from"],
                    "walk_dist_m": int(s["walk_dist_m"]),
                    "travel_time_s": int(s["travel_time_s"]),
                    "unreachable": bool(s["unreachable"]),
                    "directions_url": s["directions_url"],
                    "arrive_fmt": str(s["arrive_fmt"]),
                    "links": [int(s["link_num"])],
                }
            )

    total_walk_m = int(sum(agent_walk_totals.values()))
    build_time_sec = int(max((s["depart"] for s in steps), default=0))

    id_hash_input = json.dumps(
        {
            "title": title,
            "portals": [p["name"] for p in portals_data],
            "links": [(s["origin"], s["dest"]) for s in steps],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    plan_id = hashlib.sha256(id_hash_input.encode("utf-8")).hexdigest()[:12]

    meta = {
        "title": title,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "faction": faction,
        "res_colors": res_flag,
        "accent_color": accent,
        "num_portals": int(len(plan.portals)),
        "num_links": int(plan.graph.num_links),
        "num_fields": int(plan.graph.num_fields),
        "num_agents": int(plan.num_agents),
        "max_keys_needed": int(plan.graph.max_keys),
        "total_keys_needed": int(total_keys_needed),
        "total_keys_have": int(total_keys_have),
        "total_keys_remaining": int(total_keys_remaining),
        "ap_portals": int(ap_portals),
        "ap_links": int(plan.graph.ap_links),
        "ap_fields": int(plan.graph.ap_fields),
        "ap_total": int(plan.graph.ap),
        "build_time_sec": build_time_sec,
        "build_time_fmt": _format_duration(build_time_sec),
        "total_walk_m": total_walk_m,
        "total_walk_fmt": _format_distance(total_walk_m),
        "routing_used": routing_used,
        "travel_mode": travel_mode,
        "travel_mode_label": travel_mode_label,
        "has_route_geometries": bool(route_svg_by_leg),
        "center": {
            "lat": float(plan.LL_center[1]),
            "lon": float(plan.LL_center[0]),
        },
        "zoom": int(plan.zoom),
        "google_map_data_uri": google_map_data_uri,
        "map_bg_data_uri": map_bg_data_uri,
        "map_bg_source": map_bg_source,
        "map_bg_attribution": map_bg_attribution,
        "scale_bar": scale_bar,
        "plan_id": plan_id,
    }

    return {
        "meta": meta,
        "portals": portals_data,
        "steps": steps,
        "agents": agents_data,
        "grouped_stops": grouped_stops,
    }


def _md_escape(text):
    """Escape pipe characters for Markdown table cells."""
    return str(text).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def render_markdown(data):
    """Render a clean, portable Markdown report from build_plan_data() output."""
    m = data["meta"]
    portals = data["portals"]
    steps = data["steps"]
    agents = data["agents"]
    grouped_stops = data["grouped_stops"]
    portal_by_id = {p["id"]: p for p in portals}
    step_by_num = {s["link_num"]: s for s in steps}

    lines = []
    lines.append("# {0} — Maxfield Plan".format(m["title"]))
    lines.append("")
    lines.append(
        "**Faction:** {0} | **Mode:** {1} | **Agents:** {2} | **Est. Build Time:** {3} | "
        "**Est. Distance:** {4} | **Generated:** {5}".format(
            m["faction"],
            m.get("travel_mode_label", "Walking (Straight-line)"),
            m["num_agents"],
            m["build_time_fmt"],
            m["total_walk_fmt"],
            m["generated_at"],
        )
    )
    lines.append("")

    # Summary Table
    lines.append("## Plan Summary")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("| --- | ---: |")
    lines.append("| Portals | {0} |".format(m["num_portals"]))
    lines.append("| Links | {0} |".format(m["num_links"]))
    lines.append("| Control Fields | {0} |".format(m["num_fields"]))
    lines.append("| Max Keys (Single Portal) | {0} |".format(m["max_keys_needed"]))
    lines.append(
        "| Total Keys Needed / Remaining | {0} / {1} |".format(
            m["total_keys_needed"], m["total_keys_remaining"]
        )
    )
    lines.append("| AP from Portals | {0:,} |".format(m["ap_portals"]))
    lines.append("| AP from Links | {0:,} |".format(m["ap_links"]))
    lines.append("| AP from Fields | {0:,} |".format(m["ap_fields"]))
    lines.append("| **Total AP** | **{0:,}** |".format(m["ap_total"]))
    lines.append("")

    # Key Preparation Table
    lines.append("## Key Preparation")
    lines.append("")
    lines.append("| Done | # | Portal | Needed | Have | Remaining | Links |")
    lines.append("| :---: | ---: | --- | ---: | ---: | ---: | --- |")
    for p in portals:
        sbul_tag = " *(SBUL)*" if p["sbul"] else ""
        links_cell = "[Intel]({0}) · [Maps]({1})".format(p["intel_url"], p["gmaps_url"])
        lines.append(
            "| ☐ | {0} | {1}{2} | {3} | {4} | {5} | {6} |".format(
                p["id"],
                _md_escape(p["name"]),
                sbul_tag,
                p["keys_needed"],
                p["keys_have"],
                p["keys_remaining"],
                links_cell,
            )
        )
    lines.append("")

    # Ownership Preparation
    lines.append("## Ownership Preparation")
    lines.append("")
    incoming = [p for p in portals if p["first_link_type"] == "incoming"]
    outgoing = [p for p in portals if p["first_link_type"] == "outgoing"]

    lines.append("### Deploy Before Linking (First Link Incoming)")
    lines.append("")
    if incoming:
        for p in incoming:
            lines.append(
                "- [ ] **#{0}** {1} ([Intel]({2}) · [Maps]({3}))".format(
                    p["id"], p["name"], p["intel_url"], p["gmaps_url"]
                )
            )
    else:
        lines.append("_None_")
    lines.append("")

    lines.append("### Deploy on Arrival (First Link Outgoing)")
    lines.append("")
    if outgoing:
        for p in outgoing:
            lines.append(
                "- [ ] **#{0}** {1} ([Intel]({2}) · [Maps]({3}))".format(
                    p["id"], p["name"], p["intel_url"], p["gmaps_url"]
                )
            )
    else:
        lines.append("_None_")
    lines.append("")

    # Multi-agent key distribution
    if m["num_agents"] > 1:
        lines.append("## Agent Key Distribution")
        lines.append("")
        for a in agents:
            lines.append(
                "### Agent {0} — {1} links · {2} fields · {3}".format(
                    a["agent"],
                    a["num_links"],
                    a["num_fields"],
                    _format_distance(a["walk_dist_m"]),
                )
            )
            lines.append("")
            if a["keys"]:
                lines.append("| Done | # | Portal | Keys Needed |")
                lines.append("| :---: | ---: | --- | ---: |")
                for k in a["keys"]:
                    lines.append(
                        "| ☐ | {0} | {1} | {2} |".format(
                            k["portal_id"], _md_escape(k["portal_name"]), k["needed"]
                        )
                    )
            else:
                lines.append("_No keys required._")
            lines.append("")

    # Step-by-Step Linking Plan (Grouped by Stop)
    lines.append("## Step-by-Step Linking Plan")
    lines.append("")
    move_verb = "Drive" if m.get("travel_mode") == "drive" else "Walk"
    for stop in grouped_stops:
        walk_note = ""
        if stop["walk_from"] is not None:
            prev_p = portal_by_id.get(stop["walk_from"])
            prev_label = "#{0} {1}".format(stop["walk_from"], prev_p["name"]) if prev_p else "#{0}".format(stop["walk_from"])
            dur_str = _format_duration(stop.get("travel_time_s", 0))
            unreach_str = " *(unreachable on network — straight-line fallback)*" if stop.get("unreachable") else ""
            dir_str = " · [Directions]({0})".format(stop["directions_url"]) if stop.get("directions_url") else ""
            walk_note = " — {0} {1} ({2}) from {3}{4}{5}".format(
                move_verb, _format_distance(stop["walk_dist_m"]), dur_str, prev_label, unreach_str, dir_str
            )
        stop_portal = portal_by_id.get(stop["portal_id"])
        park_note = ""
        if stop_portal and stop_portal.get("off_road_warning"):
            park_note = " *(Park & walk ~{0:.0f} m from road)*".format(stop_portal["snap_dist_m"])
        agent_tag = " [Agent {0}]".format(stop["agent"]) if m["num_agents"] > 1 else ""
        lines.append(
            "### Stop {0}{1}: #{2} {3}{4}{5}".format(
                stop["stop_num"],
                agent_tag,
                stop["portal_id"],
                stop["portal_name"],
                park_note,
                walk_note,
            )
        )
        lines.append("")
        for lnum in stop["links"]:
            s = step_by_num[lnum]
            field_note = (
                " *(creates {0} field{1}, +{2:,} AP)*".format(
                    s["fields_created"],
                    "s" if s["fields_created"] != 1 else "",
                    s["ap_gained"],
                )
                if s["fields_created"] > 0
                else " *(+{0:,} AP)*".format(s["ap_gained"])
            )
            multi_note = " — Agent {0}".format(s["agent"]) if m["num_agents"] > 1 else ""
            lines.append(
                "- [ ] **Link #{0}** → **#{1}** {2}{3}{4}".format(
                    s["link_num"], s["dest"], s["dest_name"], field_note, multi_note
                )
            )
        lines.append("")

    # Master Link Order table for multi-agent coordination
    if m["num_agents"] > 1:
        lines.append("## Master Link Order")
        lines.append("")
        lines.append("| Link # | Time | Agent | Origin | Destination | Fields | +AP |")
        lines.append("| ---: | ---: | ---: | --- | --- | ---: | ---: |")
        for s in steps:
            lines.append(
                "| {0} | {1} | {2} | #{3} {4} | #{5} {6} | {7} | {8:,} |".format(
                    s["link_num"],
                    s["arrive_fmt"],
                    s["agent"],
                    s["origin"],
                    _md_escape(s["origin_name"]),
                    s["dest"],
                    _md_escape(s["dest_name"]),
                    s["fields_created"],
                    s["ap_gained"],
                )
            )
        lines.append("")

    # Portal Directory
    lines.append("## Portal Directory")
    lines.append("")
    lines.append("| # | Portal | Coordinates | Keys | Outgoing | SBUL | Map Links |")
    lines.append("| ---: | --- | --- | ---: | ---: | :---: | --- |")
    for p in portals:
        park_note = (
            " *(Park & walk ~{0:.0f} m from road)*".format(p["snap_dist_m"])
            if p.get("off_road_warning")
            else ""
        )
        lines.append(
            "| {0} | {1}{2} | `{3:.6f}, {4:.6f}` | {5} | {6} | {7} | [Intel]({8}) · [Maps]({9}) |".format(
                p["id"],
                _md_escape(p["name"]),
                park_note,
                p["lat"],
                p["lon"],
                p["keys_needed"],
                p["outgoing_links"],
                "Yes" if p["sbul"] else "No",
                p["intel_url"],
                p["gmaps_url"],
            )
        )
    lines.append("")

    return "\n".join(lines)


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__PAGE_TITLE__</title>
<style>
  :root {
    --accent: __ACCENT_COLOR__;
    --accent-soft: __ACCENT_SOFT__;
    --bg: #0d1117;
    --bg-elevated: #161b22;
    --bg-subtle: #1c222b;
    --border: #30363d;
    --text: #e6edf3;
    --text-muted: #8b949e;
    --danger: #f85149;
    --warn: #f59e0b;
    --agent-color: #d946ef;
    --shadow: 0 8px 24px rgba(0,0,0,0.35);
    --radius: 10px;
  }
  [data-theme="light"] {
    --bg: #f6f8fa;
    --bg-elevated: #ffffff;
    --bg-subtle: #f0f3f6;
    --border: #d0d7de;
    --text: #1f2328;
    --text-muted: #656d76;
    --danger: #cf222e;
    --warn: #d97706;
    --agent-color: #c026d3;
    --shadow: 0 4px 14px rgba(31,35,40,0.08);
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
  }
  a { color: var(--accent); text-decoration: none; }
  a:hover { text-decoration: underline; }
  button, select, input[type="search"], input[type="text"] {
    font-family: inherit;
    color: var(--text);
  }
  .container {
    max-width: 1380px;
    margin: 0 auto;
    padding: 16px 20px 40px;
  }
  .topbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding-bottom: 14px;
    border-bottom: 1px solid var(--border);
    margin-bottom: 16px;
  }
  .title-block h1 {
    margin: 0 0 4px 0;
    font-size: 1.45rem;
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }
  .badge {
    display: inline-flex;
    align-items: center;
    padding: 2px 10px;
    border-radius: 999px;
    font-size: 0.75rem;
    font-weight: 600;
    border: 1px solid var(--accent);
    color: var(--accent);
    background: var(--accent-soft);
  }
  .subtitle {
    font-size: 0.85rem;
    color: var(--text-muted);
  }
  .top-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
  }
  .btn {
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 7px 12px;
    border-radius: 7px;
    font-size: 0.84rem;
    font-weight: 500;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  .btn:hover { border-color: var(--accent); }
  .btn-primary {
    background: var(--accent);
    color: #091016;
    border-color: var(--accent);
    font-weight: 600;
  }
  .btn-primary:hover { opacity: 0.9; }
  .btn-sm { padding: 4px 9px; font-size: 0.78rem; }
  .btn.active {
    background: var(--accent-soft);
    border-color: var(--accent);
    color: var(--accent);
  }
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
    gap: 10px;
    margin-bottom: 16px;
  }
  .kpi-card {
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 11px 14px;
  }
  .kpi-label {
    font-size: 0.74rem;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--text-muted);
  }
  .kpi-value {
    font-size: 1.35rem;
    font-weight: 700;
    margin-top: 2px;
  }
  .kpi-sub {
    font-size: 0.76rem;
    color: var(--text-muted);
    margin-top: 2px;
  }
  .workspace {
    display: grid;
    grid-template-columns: minmax(340px, 560px) minmax(0, 1fr);
    gap: 18px;
    align-items: start;
  }
  @media (max-width: 1020px) {
    .workspace { grid-template-columns: 1fr; }
  }
  .panel {
    background: var(--bg-elevated);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    box-shadow: var(--shadow);
    overflow: hidden;
  }
  .map-panel {
    position: sticky;
    top: 14px;
  }
  @media (max-width: 1020px) {
    .map-panel { position: static; }
  }
  .panel-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 8px;
    padding: 10px 14px;
    border-bottom: 1px solid var(--border);
    background: var(--bg-subtle);
  }
  .panel-title {
    font-weight: 600;
    font-size: 0.92rem;
  }
  .map-toggles {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
    font-size: 0.78rem;
  }
  .map-toggles label {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    cursor: pointer;
    color: var(--text-muted);
  }
  .svg-wrap {
    position: relative;
    background: var(--bg);
    aspect-ratio: 1 / 1;
    width: 100%;
    overflow: hidden;
  }
  svg#plan-svg {
    width: 100%;
    height: 100%;
    display: block;
    user-select: none;
  }
  .zoom-controls {
    position: absolute;
    top: 10px;
    right: 10px;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
  .zoom-controls button {
    width: 30px;
    height: 30px;
    border-radius: 6px;
    border: 1px solid var(--border);
    background: var(--bg-elevated);
    color: var(--text);
    cursor: pointer;
    font-weight: 700;
    font-size: 0.95rem;
    opacity: 0.92;
  }
  .zoom-controls button:hover { border-color: var(--accent); opacity: 1; }
  .playback-bar {
    padding: 12px 14px;
    border-top: 1px solid var(--border);
    background: var(--bg-elevated);
  }
  .playback-controls {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    margin-bottom: 8px;
  }
  .playback-controls select {
    background: var(--bg-subtle);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 4px 8px;
    font-size: 0.8rem;
    margin-left: auto;
  }
  .step-slider {
    width: 100%;
    accent-color: var(--accent);
    cursor: pointer;
  }
  .step-readout {
    margin-top: 8px;
    padding: 8px 10px;
    border-radius: 7px;
    background: var(--bg-subtle);
    border: 1px solid var(--border);
    font-size: 0.83rem;
  }
  .step-readout-main { font-weight: 600; }
  .step-readout-sub { color: var(--text-muted); font-size: 0.78rem; margin-top: 2px; }
  .portal-inspector {
    padding: 10px 14px;
    border-top: 1px solid var(--border);
    background: var(--bg-subtle);
    font-size: 0.84rem;
  }
  .portal-inspector-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    margin-bottom: 4px;
  }
  .tabs {
    display: flex;
    flex-wrap: wrap;
    border-bottom: 1px solid var(--border);
    background: var(--bg-subtle);
  }
  .tab-btn {
    border: none;
    background: transparent;
    padding: 11px 16px;
    font-size: 0.88rem;
    font-weight: 600;
    color: var(--text-muted);
    cursor: pointer;
    border-bottom: 2px solid transparent;
  }
  .tab-btn:hover { color: var(--text); }
  .tab-btn.active {
    color: var(--accent);
    border-bottom-color: var(--accent);
    background: var(--bg-elevated);
  }
  .tab-content { padding: 14px; }
  .tab-pane { display: none; }
  .tab-pane.active { display: block; }
  .section-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 12px;
  }
  .progress-wrap {
    display: flex;
    align-items: center;
    gap: 10px;
    flex: 1 1 220px;
  }
  .progress-track {
    flex: 1;
    height: 8px;
    background: var(--bg-subtle);
    border: 1px solid var(--border);
    border-radius: 999px;
    overflow: hidden;
  }
  .progress-fill {
    height: 100%;
    background: var(--accent);
    width: 0%;
    transition: width 0.15s ease;
  }
  .progress-label {
    font-size: 0.8rem;
    color: var(--text-muted);
    white-space: nowrap;
  }
  .pill-group {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }
  .table-wrap {
    overflow-x: auto;
    border: 1px solid var(--border);
    border-radius: 8px;
    margin-bottom: 16px;
  }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.85rem;
  }
  th, td {
    padding: 8px 10px;
    border-bottom: 1px solid var(--border);
    text-align: left;
    vertical-align: middle;
  }
  th {
    background: var(--bg-subtle);
    font-size: 0.76rem;
    text-transform: uppercase;
    letter-spacing: 0.03em;
    color: var(--text-muted);
    white-space: nowrap;
  }
  tr:last-child td { border-bottom: none; }
  tr.clickable-row { cursor: pointer; }
  tr.clickable-row:hover { background: var(--bg-subtle); }
  tr.active-step { background: var(--accent-soft); }
  tr.checked-row td:not(:first-child) { opacity: 0.55; text-decoration: line-through; }
  .num { text-align: right; font-variant-numeric: tabular-nums; }
  .center { text-align: center; }
  input[type="checkbox"] {
    width: 16px;
    height: 16px;
    accent-color: var(--accent);
    cursor: pointer;
  }
  .tag {
    display: inline-block;
    padding: 1px 7px;
    border-radius: 999px;
    font-size: 0.72rem;
    font-weight: 600;
    border: 1px solid var(--border);
    background: var(--bg-subtle);
    color: var(--text-muted);
  }
  .tag-warn { border-color: var(--warn); color: var(--warn); }
  .tag-accent { border-color: var(--accent); color: var(--accent); background: var(--accent-soft); }
  .two-col {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    gap: 12px;
  }
  .subcard {
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 12px;
    background: var(--bg-subtle);
  }
  .subcard h3 {
    margin: 0 0 8px 0;
    font-size: 0.9rem;
  }
  .checklist {
    list-style: none;
    margin: 0;
    padding: 0;
  }
  .checklist li {
    display: flex;
    align-items: flex-start;
    gap: 8px;
    padding: 6px 4px;
    border-bottom: 1px solid var(--border);
    font-size: 0.84rem;
  }
  .checklist li:last-child { border-bottom: none; }
  .checklist li.checked-item .item-label {
    opacity: 0.55;
    text-decoration: line-through;
  }
  .stop-card {
    border: 1px solid var(--border);
    border-radius: 8px;
    margin-bottom: 12px;
    overflow: hidden;
  }
  .stop-header {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    padding: 8px 12px;
    background: var(--bg-subtle);
    border-bottom: 1px solid var(--border);
    font-weight: 600;
    font-size: 0.87rem;
  }
  .stop-links {
    list-style: none;
    margin: 0;
    padding: 0;
  }
  .stop-link-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 8px 12px;
    border-bottom: 1px solid var(--border);
    font-size: 0.85rem;
    cursor: pointer;
  }
  .stop-link-item:last-child { border-bottom: none; }
  .stop-link-item:hover { background: var(--bg-subtle); }
  .stop-link-item.active-step { background: var(--accent-soft); }
  .stop-link-item.checked-item .link-desc {
    opacity: 0.55;
    text-decoration: line-through;
  }
  .link-left {
    display: flex;
    align-items: center;
    gap: 9px;
  }
  .link-meta {
    font-size: 0.77rem;
    color: var(--text-muted);
    white-space: nowrap;
  }
  .search-input {
    background: var(--bg-subtle);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 6px 10px;
    font-size: 0.84rem;
    min-width: 220px;
  }
  .agent-card {
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 12px;
    margin-bottom: 12px;
    background: var(--bg);
  }
  .agent-card h3 {
    margin: 0 0 6px 0;
    font-size: 0.96rem;
    display: flex;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 8px;
  }
  .portal-node { cursor: pointer; }
  .portal-node:hover circle { stroke-width: 3px; }
  .map-bg-osm {
    filter: invert(0.92) hue-rotate(180deg) brightness(0.88) contrast(0.94);
    opacity: 0.78;
  }
  [data-theme="light"] .map-bg-osm {
    filter: none;
    opacity: 0.88;
  }
  svg#plan-svg.can-pan { cursor: grab; }
  svg#plan-svg.panning { cursor: grabbing; }
  .print-only-heading { display: none; }
  @media print {
    body { background: #ffffff; color: #111111; }
    .top-actions, .zoom-controls, .playback-controls, .step-slider, .tabs, .map-toggles, .search-input { display: none !important; }
    .map-bg-osm { filter: none !important; opacity: 0.9 !important; }
    .workspace { grid-template-columns: 1fr; }
    .map-panel { position: static; page-break-after: always; }
    .panel { box-shadow: none; border-color: #cccccc; }
    .tab-pane { display: block !important; margin-bottom: 20px; }
    .print-only-heading { display: block; margin: 14px 0 8px; font-size: 1.05rem; border-bottom: 1px solid #cccccc; padding-bottom: 4px; }
  }
</style>
</head>
<body>
<div class="container">
  <header class="topbar">
    <div class="title-block">
      <h1>
        <span id="plan-title"></span>
        <span class="badge" id="faction-badge"></span>
      </h1>
      <div class="subtitle" id="plan-subtitle"></div>
    </div>
    <div class="top-actions">
      <button type="button" class="btn" id="btn-theme">Light / Dark</button>
      <button type="button" class="btn" id="btn-print">Print / PDF</button>
      <button type="button" class="btn" id="btn-reset-checks">Reset Checklists</button>
    </div>
  </header>

  <section class="kpi-grid" id="kpi-grid"></section>

  <div class="workspace">
    <aside class="panel map-panel">
      <div class="panel-header">
        <span class="panel-title">Interactive Field Map</span>
        <div class="map-toggles">
          <label id="wrap-toggle-map-bg"><input type="checkbox" id="toggle-map-bg"> Map</label>
          <label><input type="checkbox" id="toggle-ghost" checked> Full plan ghost</label>
          <label><input type="checkbox" id="toggle-route"> Full route</label>
          <label><input type="checkbox" id="toggle-names"> Portal names</label>
        </div>
      </div>
      <div class="svg-wrap">
        <svg id="plan-svg" viewBox="0 0 640 640" xmlns="http://www.w3.org/2000/svg"></svg>
        <div class="zoom-controls">
          <button type="button" id="zoom-in" title="Zoom in">+</button>
          <button type="button" id="zoom-out" title="Zoom out">-</button>
          <button type="button" id="zoom-reset" title="Reset zoom">1x</button>
        </div>
      </div>
      <div class="playback-bar">
        <div class="playback-controls">
          <button type="button" class="btn btn-sm" id="step-first" title="Start (Step 0)">|&lt;</button>
          <button type="button" class="btn btn-sm" id="step-prev" title="Previous step">&lt;</button>
          <button type="button" class="btn btn-sm btn-primary" id="step-play">Play</button>
          <button type="button" class="btn btn-sm" id="step-next" title="Next step">&gt;</button>
          <button type="button" class="btn btn-sm" id="step-last" title="Final plan">&gt;|</button>
          <select id="play-speed" title="Playback speed">
            <option value="500">0.5s / step</option>
            <option value="1000" selected>1.0s / step</option>
            <option value="1800">1.8s / step</option>
          </select>
        </div>
        <input type="range" class="step-slider" id="step-slider" min="0" max="0" value="0">
        <div class="step-readout" id="step-readout"></div>
      </div>
      <div class="portal-inspector" id="portal-inspector">
        <span class="subtitle">Click any portal on the map to inspect keys, links, and map links.</span>
      </div>
    </aside>

    <main class="panel">
      <nav class="tabs" id="main-tabs">
        <button type="button" class="tab-btn active" data-tab="tab-linking">Linking Plan</button>
        <button type="button" class="tab-btn" data-tab="tab-prep">Preparation</button>
        <button type="button" class="tab-btn" data-tab="tab-agents">Agents</button>
        <button type="button" class="tab-btn" data-tab="tab-portals">Portals</button>
      </nav>
      <div class="tab-content">
        <section class="tab-pane active" id="tab-linking">
          <h2 class="print-only-heading">Linking Plan</h2>
          <div class="section-bar">
            <div class="progress-wrap">
              <div class="progress-track"><div class="progress-fill" id="links-progress-fill"></div></div>
              <span class="progress-label" id="links-progress-label"></span>
            </div>
            <div class="pill-group" id="agent-filter-pills"></div>
            <div class="pill-group">
              <button type="button" class="btn btn-sm active" id="view-by-stop">By Stop</button>
              <button type="button" class="btn btn-sm" id="view-all-links">All Links</button>
            </div>
          </div>
          <div id="linking-container"></div>
        </section>

        <section class="tab-pane" id="tab-prep">
          <h2 class="print-only-heading">Key &amp; Ownership Preparation</h2>
          <div class="section-bar">
            <div class="progress-wrap">
              <div class="progress-track"><div class="progress-fill" id="keys-progress-fill"></div></div>
              <span class="progress-label" id="keys-progress-label"></span>
            </div>
            <label style="font-size:0.83rem;display:inline-flex;align-items:center;gap:6px;cursor:pointer;">
              <input type="checkbox" id="filter-remaining-keys"> Remaining &gt; 0 only
            </label>
          </div>
          <div id="key-prep-container"></div>
          <div class="two-col" id="ownership-prep-container"></div>
        </section>

        <section class="tab-pane" id="tab-agents">
          <h2 class="print-only-heading">Agents</h2>
          <div id="agents-container"></div>
        </section>

        <section class="tab-pane" id="tab-portals">
          <h2 class="print-only-heading">Portal Directory</h2>
          <div class="section-bar">
            <input type="search" class="search-input" id="portal-search" placeholder="Filter portals by name or #...">
            <span class="subtitle" id="portal-count-label"></span>
          </div>
          <div id="portals-container"></div>
        </section>
      </div>
    </main>
  </div>
</div>

<script id="plan-data" type="application/json">__PLAN_JSON__</script>
<script>
(function () {
  "use strict";

  const DATA = JSON.parse(document.getElementById("plan-data").textContent);
  const META = DATA.meta;
  const PORTALS = DATA.portals;
  const STEPS = DATA.steps;
  const AGENTS = DATA.agents;
  const GROUPED_STOPS = DATA.grouped_stops;
  const PORTAL_BY_ID = Object.create(null);
  PORTALS.forEach(function (p) { PORTAL_BY_ID[p.id] = p; });
  const STEP_BY_NUM = Object.create(null);
  STEPS.forEach(function (s) { STEP_BY_NUM[s.link_num] = s; });

  const STORAGE_KEY = "maxfield_" + META.plan_id;
  const THEME_KEY = "maxfield_theme";

  let state = loadState();
  let currentStep = STEPS.length; // Show completed plan on initial load
  let playTimer = null;
  let selectedAgentFilter = 0; // 0 = All
  let linkingViewMode = "stop"; // "stop" or "all"
  let selectedPortalId = null;
  let zoomLevel = 1.0;
  let viewCenter = { x: 320, y: 320 };
  let dragState = null;
  let suppressNextClick = false;

  function defaultState() {
    return { links: {}, keys: {}, ownership: {}, agentKeys: {} };
  }

  function loadState() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return defaultState();
      const parsed = JSON.parse(raw);
      return {
        links: parsed.links || {},
        keys: parsed.keys || {},
        ownership: parsed.ownership || {},
        agentKeys: parsed.agentKeys || {}
      };
    } catch (e) {
      return defaultState();
    }
  }

  function saveState() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch (e) {}
  }

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    try { localStorage.setItem(THEME_KEY, theme); } catch (e) {}
  }

  (function initTheme() {
    let saved = "dark";
    try { saved = localStorage.getItem(THEME_KEY) || "dark"; } catch (e) {}
    applyTheme(saved);
  })();

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtInt(n) {
    return Number(n).toLocaleString();
  }

  function fmtDist(m) {
    return m >= 1000 ? (m / 1000).toFixed(2) + " km" : m + " m";
  }

  function fmtTime(sec) {
    const s = Math.max(0, Math.round(sec));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const mm = String(m).padStart(2, "0");
    const rr = String(r).padStart(2, "0");
    return h > 0 ? h + ":" + mm + ":" + rr : mm + ":" + rr;
  }

  function renderHeaderAndKpis() {
    document.getElementById("plan-title").textContent = META.title;
    document.getElementById("faction-badge").textContent = META.faction;
    document.getElementById("plan-subtitle").textContent =
      (META.travel_mode_label || "Walking (Straight-line)") +
      " · " + META.num_agents + " agent" + (META.num_agents === 1 ? "" : "s") +
      " · Generated " + META.generated_at +
      " · Scrub playback below or click any step";

    const kpis = [
      { label: "Portals", value: fmtInt(META.num_portals), sub: "Max " + META.max_keys_needed + " keys on one portal" },
      { label: "Links", value: fmtInt(META.num_links), sub: fmtInt(META.ap_links) + " AP" },
      { label: "Fields", value: fmtInt(META.num_fields), sub: fmtInt(META.ap_fields) + " AP" },
      { label: "Total AP", value: fmtInt(META.ap_total), sub: "Portals: " + fmtInt(META.ap_portals) },
      { label: "Keys Needed", value: fmtInt(META.total_keys_needed), sub: fmtInt(META.total_keys_remaining) + " remaining to farm" },
      { label: "Est. Time & Distance", value: META.build_time_fmt, sub: META.total_walk_fmt + " (" + (META.travel_mode_label || "Walking") + ")" }
    ];
    const grid = document.getElementById("kpi-grid");
    grid.innerHTML = kpis.map(function (k) {
      return '<div class="kpi-card">' +
        '<div class="kpi-label">' + escapeHtml(k.label) + '</div>' +
        '<div class="kpi-value">' + escapeHtml(k.value) + '</div>' +
        '<div class="kpi-sub">' + escapeHtml(k.sub) + '</div>' +
      '</div>';
    }).join("");
  }

  function svgEl(tag, attrs) {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        el.setAttribute(k, String(attrs[k]));
      });
    }
    return el;
  }

  function updateViewBox() {
    const svg = document.getElementById("plan-svg");
    const size = 640 / zoomLevel;
    viewCenter.x = Math.max(size / 2, Math.min(640 - size / 2, viewCenter.x));
    viewCenter.y = Math.max(size / 2, Math.min(640 - size / 2, viewCenter.y));
    const x0 = Math.max(0, Math.min(640 - size, viewCenter.x - size / 2));
    const y0 = Math.max(0, Math.min(640 - size, viewCenter.y - size / 2));
    svg.setAttribute("viewBox", x0.toFixed(1) + " " + y0.toFixed(1) + " " + size.toFixed(1) + " " + size.toFixed(1));
    svg.classList.toggle("can-pan", zoomLevel > 1);
  }

  function renderMap() {
    const svg = document.getElementById("plan-svg");
    while (svg.firstChild) svg.removeChild(svg.firstChild);

    const mapBgCb = document.getElementById("toggle-map-bg");
    const showMapBg = mapBgCb ? mapBgCb.checked : false;
    const showGhost = document.getElementById("toggle-ghost").checked;
    const showFullRoute = document.getElementById("toggle-route").checked;
    const showNames = document.getElementById("toggle-names").checked;

    // Defs for directional arrowhead on active link
    const defs = svgEl("defs");
    const marker = svgEl("marker", {
      id: "arrow-active",
      viewBox: "0 0 10 10",
      refX: "8",
      refY: "5",
      markerWidth: "5",
      markerHeight: "5",
      orient: "auto-start-reverse"
    });
    marker.appendChild(svgEl("path", { d: "M 0 1.5 L 10 5 L 0 8.5 z", fill: "#f59e0b" }));
    defs.appendChild(marker);
    svg.appendChild(defs);

    // Layer 1: Background map image or subtle grid
    const bgUri = META.map_bg_data_uri || META.google_map_data_uri;
    if (bgUri && showMapBg) {
      const imgAttrs = {
        href: bgUri,
        x: 0,
        y: 0,
        width: 640,
        height: 640,
        preserveAspectRatio: "none"
      };
      if (META.map_bg_source === "osm") {
        imgAttrs["class"] = "map-bg-osm";
      }
      svg.appendChild(svgEl("image", imgAttrs));
    } else {
      const gridG = svgEl("g", { opacity: "0.22" });
      for (let g = 80; g < 640; g += 80) {
        gridG.appendChild(svgEl("line", { x1: g, y1: 0, x2: g, y2: 640, stroke: "var(--border)", "stroke-width": 1 }));
        gridG.appendChild(svgEl("line", { x1: 0, y1: g, x2: 640, y2: g, stroke: "var(--border)", "stroke-width": 1 }));
      }
      svg.appendChild(gridG);
    }

    // Layer 2: Ghost full-plan links
    if (showGhost) {
      const ghostG = svgEl("g", { opacity: "0.22" });
      STEPS.forEach(function (s) {
        const p1 = PORTAL_BY_ID[s.origin];
        const p2 = PORTAL_BY_ID[s.dest];
        ghostG.appendChild(svgEl("line", {
          x1: p1.svg_x, y1: p1.svg_y,
          x2: p2.svg_x, y2: p2.svg_y,
          stroke: "var(--text-muted)",
          "stroke-width": 1.2,
          "stroke-dasharray": "4 4"
        }));
      });
      svg.appendChild(ghostG);
    }

    // Layer 2b: Optional full walking/driving route overlay
    if (showFullRoute) {
      const fullRouteG = svgEl("g", { opacity: "0.45" });
      STEPS.forEach(function (s) {
        if (s.walk_from === null || s.walk_from === undefined) return;
        if (s.route_svg_points && s.route_svg_points.length >= 2) {
          const ptsStr = s.route_svg_points.map(function (pt) { return pt[0] + "," + pt[1]; }).join(" ");
          fullRouteG.appendChild(svgEl("polyline", {
            points: ptsStr,
            fill: "none",
            stroke: "var(--agent-color)",
            "stroke-width": 2.1,
            "stroke-linecap": "round",
            "stroke-linejoin": "round"
          }));
        } else {
          const pw = PORTAL_BY_ID[s.walk_from];
          const p1 = PORTAL_BY_ID[s.origin];
          fullRouteG.appendChild(svgEl("line", {
            x1: pw.svg_x, y1: pw.svg_y, x2: p1.svg_x, y2: p1.svg_y,
            stroke: "var(--agent-color)",
            "stroke-width": 1.6,
            "stroke-dasharray": "5 4"
          }));
        }
      });
      svg.appendChild(fullRouteG);
    }

    // Determine agent positions at step 0..currentStep
    const agentPos = {};
    const agentMoveLines = [];
    AGENTS.forEach(function (a) {
      if (a.start_portal !== null && a.start_portal !== undefined) {
        agentPos[a.agent] = a.start_portal;
      }
    });

    const pastFieldsG = svgEl("g");
    const newFieldsG = svgEl("g");
    const pastLinksG = svgEl("g");
    const activeLinksG = svgEl("g");

    for (let idx = 0; idx < currentStep; idx++) {
      const s = STEPS[idx];
      const isActive = (idx === currentStep - 1);
      const p1 = PORTAL_BY_ID[s.origin];
      const p2 = PORTAL_BY_ID[s.dest];

      if (isActive && s.walk_from !== null && s.walk_from !== undefined) {
        const pw = PORTAL_BY_ID[s.walk_from];
        agentMoveLines.push({
          x1: pw.svg_x,
          y1: pw.svg_y,
          x2: p1.svg_x,
          y2: p1.svg_y,
          routePts: s.route_svg_points || null
        });
      }
      agentPos[s.agent] = s.origin;

      // Fields
      s.fields.forEach(function (fld) {
        const pts = fld.map(function (pid) {
          const p = PORTAL_BY_ID[pid];
          return p.svg_x + "," + p.svg_y;
        }).join(" ");
        if (isActive) {
          newFieldsG.appendChild(svgEl("polygon", {
            points: pts,
            fill: "#ef4444",
            "fill-opacity": "0.35",
            stroke: "#f59e0b",
            "stroke-width": 1
          }));
        } else {
          pastFieldsG.appendChild(svgEl("polygon", {
            points: pts,
            fill: META.accent_color,
            "fill-opacity": "0.22",
            stroke: "none"
          }));
        }
      });

      // Links
      if (isActive) {
        // Shorten end slightly so arrowhead sits right before portal circle
        const dx = p2.svg_x - p1.svg_x;
        const dy = p2.svg_y - p1.svg_y;
        const dist = Math.hypot(dx, dy) || 1;
        const shorten = Math.min(10, dist * 0.2);
        const x2s = p2.svg_x - (dx / dist) * shorten;
        const y2s = p2.svg_y - (dy / dist) * shorten;
        activeLinksG.appendChild(svgEl("line", {
          x1: p1.svg_x, y1: p1.svg_y,
          x2: x2s, y2: y2s,
          stroke: "#f59e0b",
          "stroke-width": 3,
          "marker-end": "url(#arrow-active)"
        }));
      } else {
        pastLinksG.appendChild(svgEl("line", {
          x1: p1.svg_x, y1: p1.svg_y,
          x2: p2.svg_x, y2: p2.svg_y,
          stroke: META.accent_color,
          "stroke-width": 1.8,
          "stroke-opacity": "0.88"
        }));
      }
    }

    svg.appendChild(pastFieldsG);
    svg.appendChild(newFieldsG);
    svg.appendChild(pastLinksG);

    // Movement lines (real OSM polyline if available, else straight dashed line)
    if (agentMoveLines.length > 0) {
      const moveG = svgEl("g");
      agentMoveLines.forEach(function (ml) {
        if (ml.routePts && ml.routePts.length >= 2) {
          const ptsStr = ml.routePts.map(function (pt) { return pt[0] + "," + pt[1]; }).join(" ");
          moveG.appendChild(svgEl("polyline", {
            points: ptsStr,
            fill: "none",
            stroke: "var(--agent-color)",
            "stroke-width": 3,
            "stroke-linecap": "round",
            "stroke-linejoin": "round"
          }));
        } else {
          moveG.appendChild(svgEl("line", {
            x1: ml.x1, y1: ml.y1, x2: ml.x2, y2: ml.y2,
            stroke: "var(--agent-color)",
            "stroke-width": 2.4,
            "stroke-dasharray": "6 4"
          }));
        }
      });
      svg.appendChild(moveG);
    }

    svg.appendChild(activeLinksG);

    // Portals
    const portalsG = svgEl("g");
    const activeStep = currentStep > 0 ? STEPS[currentStep - 1] : null;
    PORTALS.forEach(function (p) {
      const isSelected = (selectedPortalId === p.id);
      const isEndpoint = activeStep && (activeStep.origin === p.id || activeStep.dest === p.id);
      const nodeG = svgEl("g", { "class": "portal-node", "data-portal-id": p.id });

      if (isSelected || isEndpoint) {
        nodeG.appendChild(svgEl("circle", {
          cx: p.svg_x, cy: p.svg_y, r: isSelected ? 12 : 10,
          fill: "none",
          stroke: isSelected ? "#ffffff" : "#f59e0b",
          "stroke-width": 2
        }));
      }

      nodeG.appendChild(svgEl("circle", {
        cx: p.svg_x, cy: p.svg_y, r: 6.5,
        fill: META.accent_color,
        stroke: "#0d1117",
        "stroke-width": 1.8
      }));

      const labelText = showNames ? (p.id + " · " + p.name) : String(p.id);
      const txt = svgEl("text", {
        x: p.svg_x + p.label_dx,
        y: p.svg_y + p.label_dy,
        "text-anchor": p.label_anchor,
        fill: "var(--text)",
        stroke: "var(--bg)",
        "stroke-width": 3,
        "paint-order": "stroke",
        "font-size": showNames ? "10.5" : "12.5",
        "font-weight": "700"
      });
      txt.textContent = labelText;
      nodeG.appendChild(txt);

      nodeG.addEventListener("click", function () {
        if (suppressNextClick) return;
        selectPortal(p.id);
      });
      portalsG.appendChild(nodeG);
    });
    svg.appendChild(portalsG);

    // Agent badges
    const agentsG = svgEl("g");
    const posGroups = Object.create(null);
    Object.keys(agentPos).forEach(function (aNum) {
      const pid = agentPos[aNum];
      if (!posGroups[pid]) posGroups[pid] = [];
      posGroups[pid].push(aNum);
    });
    Object.keys(posGroups).forEach(function (pidStr) {
      const pid = Number(pidStr);
      const p = PORTAL_BY_ID[pid];
      const list = posGroups[pidStr];
      list.forEach(function (aNum, idx) {
        const bx = p.svg_x + 9 + idx * 22;
        const by = p.svg_y - 20;
        const rect = svgEl("rect", {
          x: bx, y: by, width: 20, height: 15, rx: 4,
          fill: "#d946ef", stroke: "#0d1117", "stroke-width": 1
        });
        const atxt = svgEl("text", {
          x: bx + 10, y: by + 11,
          "text-anchor": "middle",
          fill: "#ffffff",
          "font-size": "9.5",
          "font-weight": "700"
        });
        atxt.textContent = "A" + aNum;
        agentsG.appendChild(rect);
        agentsG.appendChild(atxt);
      });
    });
    svg.appendChild(agentsG);

    // Compass (North arrow) & Scale bar overlay
    const hudG = svgEl("g", { opacity: "0.88" });
    hudG.appendChild(svgEl("circle", { cx: 26, cy: 26, r: 14, fill: "var(--bg-elevated)", stroke: "var(--border)", "stroke-width": 1 }));
    const nTxt = svgEl("text", { x: 26, y: 30, "text-anchor": "middle", fill: "var(--text)", "font-size": "11", "font-weight": "700" });
    nTxt.textContent = "N";
    hudG.appendChild(svgEl("polygon", { points: "26,14 23,20 29,20", fill: META.accent_color }));
    hudG.appendChild(nTxt);

    if (META.scale_bar) {
      const sb = META.scale_bar;
      const x1 = 16;
      const y1 = 620;
      const x2 = x1 + sb.pixels;
      hudG.appendChild(svgEl("rect", {
        x: x1 - 5, y: y1 - 18, width: sb.pixels + 10, height: 24, rx: 4,
        fill: "var(--bg-elevated)", "fill-opacity": "0.85", stroke: "var(--border)", "stroke-width": 1
      }));
      hudG.appendChild(svgEl("path", {
        d: "M " + x1 + " " + (y1 - 4) + " L " + x1 + " " + y1 + " L " + x2 + " " + y1 + " L " + x2 + " " + (y1 - 4),
        fill: "none", stroke: "var(--text)", "stroke-width": 1.8
      }));
      const sbTxt = svgEl("text", {
        x: x1 + sb.pixels / 2, y: y1 - 5,
        "text-anchor": "middle", fill: "var(--text)", "font-size": "10", "font-weight": "600"
      });
      sbTxt.textContent = sb.label;
      hudG.appendChild(sbTxt);
    }
    if (META.map_bg_attribution && showMapBg) {
      hudG.appendChild(svgEl("rect", {
        x: 472, y: 616, width: 160, height: 18, rx: 4,
        fill: "var(--bg-elevated)", "fill-opacity": "0.85", stroke: "var(--border)", "stroke-width": 1
      }));
      const attrTxt = svgEl("text", {
        x: 552, y: 628,
        "text-anchor": "middle", fill: "var(--text-muted)", "font-size": "9", "font-weight": "500"
      });
      attrTxt.textContent = META.map_bg_attribution;
      hudG.appendChild(attrTxt);
    }
    svg.appendChild(hudG);
    updateViewBox();
  }

  function renderPlaybackReadout() {
    const slider = document.getElementById("step-slider");
    slider.max = STEPS.length;
    slider.value = currentStep;

    const box = document.getElementById("step-readout");
    if (currentStep === 0) {
      box.innerHTML =
        '<div class="step-readout-main">Step 0 of ' + STEPS.length + ' — Initial Setup</div>' +
        '<div class="step-readout-sub">Time: 00:00 · Links: 0 · Fields: 0 · Portal AP: ' + fmtInt(META.ap_portals) + '</div>';
      return;
    }
    const s = STEPS[currentStep - 1];
    const moveVerb = META.travel_mode === "drive" ? "Drove" : "Walked";
    const walkNote = s.walk_dist_m > 0
      ? " · " + moveVerb + " " + fmtDist(s.walk_dist_m) + " (" + fmtTime(s.travel_time_s || 0) + ") from #" + s.walk_from + (s.unreachable ? " [fallback]" : "")
      : "";
    const fldNote = s.fields_created > 0 ? " · +" + s.fields_created + " field" + (s.fields_created > 1 ? "s" : "") : "";
    box.innerHTML =
      '<div class="step-readout-main">Link ' + s.link_num + ' / ' + STEPS.length +
      ' (Agent ' + s.agent + '): #' + s.origin + ' ' + escapeHtml(s.origin_name) +
      ' &rarr; #' + s.dest + ' ' + escapeHtml(s.dest_name) + '</div>' +
      '<div class="step-readout-sub">Time: ' + s.arrive_fmt + walkNote + fldNote +
      ' · +' + fmtInt(s.ap_gained) + ' AP · Cumulative: ' + s.cum_links + ' links, ' +
      s.cum_fields + ' fields, ' + fmtInt(s.cum_ap) + ' AP</div>';
  }

  function selectPortal(pid) {
    selectedPortalId = pid;
    const p = PORTAL_BY_ID[pid];
    if (!p) return;
    const box = document.getElementById("portal-inspector");
    const firstLabel = p.first_link_type === "incoming"
      ? "Deploy full resonators BEFORE linking (first link incoming)"
      : (p.first_link_type === "outgoing" ? "Deploy on arrival (first link outgoing)" : "No links");
    const parkWarn = p.off_road_warning
      ? ' <span class="tag tag-warn">Park &amp; walk (~' + Math.round(p.snap_dist_m) + ' m from road)</span>'
      : '';
    box.innerHTML =
      '<div class="portal-inspector-header">' +
        '<strong>#' + p.id + ' ' + escapeHtml(p.name) + (p.sbul ? ' <span class="tag tag-warn">SBUL</span>' : '') + parkWarn + '</strong>' +
        '<span><a href="' + escapeHtml(p.intel_url) + '" target="_blank" rel="noopener">Intel Map</a> &middot; ' +
        '<a href="' + escapeHtml(p.gmaps_url) + '" target="_blank" rel="noopener">Google Maps</a></span>' +
      '</div>' +
      '<div class="subtitle">Keys needed: <strong>' + p.keys_needed + '</strong> (have ' + p.keys_have + ', farm ' + p.keys_remaining + ') · Outgoing links: <strong>' + p.outgoing_links + '</strong> · ' + escapeHtml(firstLabel) + '</div>';
    renderMap();
  }

  function jumpToStep(stepIdx) {
    currentStep = Math.max(0, Math.min(STEPS.length, stepIdx));
    renderMap();
    renderPlaybackReadout();
    highlightActiveStepInList();
  }

  function stopPlayback() {
    if (playTimer !== null) {
      clearInterval(playTimer);
      playTimer = null;
    }
    document.getElementById("step-play").textContent = "Play";
  }

  function togglePlayback() {
    if (playTimer !== null) {
      stopPlayback();
      return;
    }
    if (currentStep >= STEPS.length) {
      jumpToStep(0);
    }
    const speed = Number(document.getElementById("play-speed").value) || 1000;
    document.getElementById("step-play").textContent = "Pause";
    playTimer = setInterval(function () {
      if (currentStep >= STEPS.length) {
        stopPlayback();
        return;
      }
      jumpToStep(currentStep + 1);
    }, speed);
  }

  function highlightActiveStepInList() {
    document.querySelectorAll("[data-step-num]").forEach(function (el) {
      const n = Number(el.getAttribute("data-step-num"));
      if (n === currentStep && currentStep > 0) el.classList.add("active-step");
      else el.classList.remove("active-step");
    });
  }

  function updateProgressBars() {
    const doneLinks = STEPS.filter(function (s) { return !!state.links[s.link_num]; }).length;
    const linkPct = STEPS.length ? (doneLinks / STEPS.length) * 100 : 0;
    document.getElementById("links-progress-fill").style.width = linkPct.toFixed(1) + "%";
    document.getElementById("links-progress-label").textContent = doneLinks + " / " + STEPS.length + " links completed";

    const keyPortals = PORTALS.filter(function (p) { return p.keys_needed > 0; });
    const doneKeys = keyPortals.filter(function (p) { return !!state.keys[p.id]; }).length;
    const keyPct = keyPortals.length ? (doneKeys / keyPortals.length) * 100 : 100;
    document.getElementById("keys-progress-fill").style.width = keyPct.toFixed(1) + "%";
    document.getElementById("keys-progress-label").textContent = doneKeys + " / " + keyPortals.length + " portals farmed";
  }

  function renderAgentFilterPills() {
    const wrap = document.getElementById("agent-filter-pills");
    if (META.num_agents <= 1) {
      wrap.innerHTML = "";
      return;
    }
    let html = '<button type="button" class="btn btn-sm ' + (selectedAgentFilter === 0 ? 'active' : '') + '" data-agent-filter="0">All Agents</button>';
    AGENTS.forEach(function (a) {
      html += '<button type="button" class="btn btn-sm ' + (selectedAgentFilter === a.agent ? 'active' : '') + '" data-agent-filter="' + a.agent + '">Agent ' + a.agent + '</button>';
    });
    wrap.innerHTML = html;
    wrap.querySelectorAll("button").forEach(function (btn) {
      btn.addEventListener("click", function () {
        selectedAgentFilter = Number(btn.getAttribute("data-agent-filter"));
        renderAgentFilterPills();
        renderLinkingList();
      });
    });
  }

  function renderLinkingList() {
    const container = document.getElementById("linking-container");
    const filteredSteps = STEPS.filter(function (s) {
      return selectedAgentFilter === 0 || s.agent === selectedAgentFilter;
    });

    if (linkingViewMode === "all") {
      let rows = filteredSteps.map(function (s) {
        const checked = !!state.links[s.link_num];
        return '<tr class="clickable-row ' + (checked ? 'checked-row ' : '') + (currentStep === s.link_num ? 'active-step' : '') + '" data-step-num="' + s.link_num + '">' +
          '<td class="center"><input type="checkbox" class="link-check" data-link-num="' + s.link_num + '" ' + (checked ? 'checked' : '') + '></td>' +
          '<td class="num"><strong>' + s.link_num + '</strong></td>' +
          '<td class="num">' + escapeHtml(s.arrive_fmt) + '</td>' +
          (META.num_agents > 1 ? '<td class="center"><span class="tag">A' + s.agent + '</span></td>' : '') +
          '<td>#' + s.origin + ' ' + escapeHtml(s.origin_name) + '</td>' +
          '<td>#' + s.dest + ' ' + escapeHtml(s.dest_name) + '</td>' +
          '<td class="num">' + (s.fields_created > 0 ? '<span class="tag tag-accent">+' + s.fields_created + '</span>' : '0') + '</td>' +
          '<td class="num">+' + fmtInt(s.ap_gained) + '</td>' +
        '</tr>';
      }).join("");
      container.innerHTML =
        '<div class="table-wrap"><table><thead><tr>' +
          '<th class="center">Done</th><th class="num">#</th><th class="num">Time</th>' +
          (META.num_agents > 1 ? '<th class="center">Agent</th>' : '') +
          '<th>Origin</th><th>Destination</th><th class="num">Fields</th><th class="num">+AP</th>' +
        '</tr></thead><tbody>' + rows + '</tbody></table></div>';
    } else {
      const filteredStops = GROUPED_STOPS.filter(function (st) {
        return selectedAgentFilter === 0 || st.agent === selectedAgentFilter;
      });
      const moveVerb = META.travel_mode === "drive" ? "Drive" : "Walk";
      container.innerHTML = filteredStops.map(function (st) {
        let walkBadge = "";
        if (st.walk_from !== null && st.walk_from !== undefined) {
          walkBadge = '<span class="tag">' + moveVerb + ' ' + fmtDist(st.walk_dist_m) + ' (' + fmtTime(st.travel_time_s || 0) + ') from #' + st.walk_from + '</span>';
          if (st.unreachable) {
            walkBadge += ' <span class="tag tag-warn">Fallback</span>';
          }
          if (st.directions_url) {
            walkBadge += ' <a class="tag tag-accent" href="' + escapeHtml(st.directions_url) + '" target="_blank" rel="noopener">Directions</a>';
          }
        }
        const stopPortal = PORTAL_BY_ID[st.portal_id];
        const parkBadge = (stopPortal && stopPortal.off_road_warning)
          ? ' <span class="tag tag-warn">Park &amp; walk (~' + Math.round(stopPortal.snap_dist_m) + ' m)</span>'
          : '';
        const agentBadge = META.num_agents > 1 ? '<span class="tag tag-accent">Agent ' + st.agent + '</span> ' : '';
        const itemsHtml = st.links.map(function (lnum) {
          const s = STEP_BY_NUM[lnum];
          const checked = !!state.links[s.link_num];
          const fldTag = s.fields_created > 0
            ? '<span class="tag tag-accent">+' + s.fields_created + ' field' + (s.fields_created > 1 ? 's' : '') + '</span> '
            : '';
          return '<li class="stop-link-item ' + (checked ? 'checked-item ' : '') + (currentStep === s.link_num ? 'active-step' : '') + '" data-step-num="' + s.link_num + '">' +
            '<div class="link-left">' +
              '<input type="checkbox" class="link-check" data-link-num="' + s.link_num + '" ' + (checked ? 'checked' : '') + '>' +
              '<span class="link-desc"><strong>Link #' + s.link_num + '</strong> &rarr; <strong>#' + s.dest + '</strong> ' + escapeHtml(s.dest_name) + '</span>' +
            '</div>' +
            '<div class="link-meta">' + fldTag + '+' + fmtInt(s.ap_gained) + ' AP</div>' +
          '</li>';
        }).join("");
        return '<div class="stop-card">' +
          '<div class="stop-header">' +
            '<span>' + agentBadge + 'Stop ' + st.stop_num + ': #' + st.portal_id + ' ' + escapeHtml(st.portal_name) + parkBadge + '</span>' +
            '<span>' + walkBadge + ' <span class="tag">' + escapeHtml(st.arrive_fmt) + '</span></span>' +
          '</div>' +
          '<ul class="stop-links">' + itemsHtml + '</ul>' +
        '</div>';
      }).join("");
    }

    // Wire events
    container.querySelectorAll(".link-check").forEach(function (cb) {
      cb.addEventListener("click", function (ev) { ev.stopPropagation(); });
      cb.addEventListener("change", function () {
        const num = cb.getAttribute("data-link-num");
        if (cb.checked) state.links[num] = true;
        else delete state.links[num];
        saveState();
        updateProgressBars();
        renderLinkingList();
      });
    });
    container.querySelectorAll("[data-step-num]").forEach(function (row) {
      row.addEventListener("click", function () {
        stopPlayback();
        jumpToStep(Number(row.getAttribute("data-step-num")));
      });
    });
    updateProgressBars();
  }

  function renderPreparationTab() {
    const onlyRem = document.getElementById("filter-remaining-keys").checked;
    const filtered = PORTALS.filter(function (p) {
      return !onlyRem || p.keys_remaining > 0;
    });
    const rows = filtered.map(function (p) {
      const checked = !!state.keys[p.id];
      return '<tr class="' + (checked ? 'checked-row' : '') + '">' +
        '<td class="center"><input type="checkbox" class="key-check" data-portal-id="' + p.id + '" ' + (checked ? 'checked' : '') + '></td>' +
        '<td class="num"><strong>' + p.id + '</strong></td>' +
        '<td>' + escapeHtml(p.name) + (p.sbul ? ' <span class="tag tag-warn">SBUL</span>' : '') + '</td>' +
        '<td class="num">' + p.keys_needed + '</td>' +
        '<td class="num">' + p.keys_have + '</td>' +
        '<td class="num"><strong>' + p.keys_remaining + '</strong></td>' +
        '<td><a href="' + escapeHtml(p.intel_url) + '" target="_blank" rel="noopener">Intel</a> &middot; <a href="' + escapeHtml(p.gmaps_url) + '" target="_blank" rel="noopener">Maps</a></td>' +
      '</tr>';
    }).join("");
    document.getElementById("key-prep-container").innerHTML =
      '<div class="table-wrap"><table><thead><tr>' +
        '<th class="center">Done</th><th class="num">#</th><th>Portal</th><th class="num">Needed</th><th class="num">Have</th><th class="num">Farm</th><th>Map Links</th>' +
      '</tr></thead><tbody>' + rows + '</tbody></table></div>';

    document.querySelectorAll(".key-check").forEach(function (cb) {
      cb.addEventListener("change", function () {
        const id = cb.getAttribute("data-portal-id");
        if (cb.checked) state.keys[id] = true;
        else delete state.keys[id];
        saveState();
        renderPreparationTab();
      });
    });

    const incoming = PORTALS.filter(function (p) { return p.first_link_type === "incoming"; });
    const outgoing = PORTALS.filter(function (p) { return p.first_link_type === "outgoing"; });

    function renderOwnList(title, list) {
      if (list.length === 0) {
        return '<div class="subcard"><h3>' + escapeHtml(title) + '</h3><p class="subtitle">None</p></div>';
      }
      const items = list.map(function (p) {
        const checked = !!state.ownership[p.id];
        return '<li class="' + (checked ? 'checked-item' : '') + '">' +
          '<input type="checkbox" class="own-check" data-own-id="' + p.id + '" ' + (checked ? 'checked' : '') + '>' +
          '<span class="item-label"><strong>#' + p.id + '</strong> ' + escapeHtml(p.name) +
          ' (<a href="' + escapeHtml(p.intel_url) + '" target="_blank" rel="noopener">Intel</a>)</span>' +
        '</li>';
      }).join("");
      return '<div class="subcard"><h3>' + escapeHtml(title) + '</h3><ul class="checklist">' + items + '</ul></div>';
    }

    document.getElementById("ownership-prep-container").innerHTML =
      renderOwnList("Deploy Before Linking (First Link Incoming)", incoming) +
      renderOwnList("Deploy on Arrival (First Link Outgoing)", outgoing);

    document.querySelectorAll(".own-check").forEach(function (cb) {
      cb.addEventListener("change", function () {
        const id = cb.getAttribute("data-own-id");
        if (cb.checked) state.ownership[id] = true;
        else delete state.ownership[id];
        saveState();
        renderPreparationTab();
      });
    });

    updateProgressBars();
  }

  function renderAgentsTab() {
    const html = AGENTS.map(function (a) {
      const keyItems = a.keys.length === 0
        ? '<p class="subtitle">No keys required.</p>'
        : '<ul class="checklist">' + a.keys.map(function (k) {
            const cKey = a.agent + "_" + k.portal_id;
            const checked = !!state.agentKeys[cKey];
            return '<li class="' + (checked ? 'checked-item' : '') + '">' +
              '<input type="checkbox" class="agent-key-check" data-ak="' + cKey + '" ' + (checked ? 'checked' : '') + '>' +
              '<span class="item-label"><strong>' + k.needed + 'x</strong> #' + k.portal_id + ' ' + escapeHtml(k.portal_name) + '</span>' +
            '</li>';
          }).join("") + '</ul>';

      const stopsText = a.stops.map(function (st) {
        return '#' + st.portal_id + ' (' + st.links.length + ' link' + (st.links.length > 1 ? 's' : '') + ')';
      }).join(" &rarr; ");

      return '<div class="agent-card">' +
        '<h3><span>Agent ' + a.agent + '</span><span class="subtitle">' +
          a.num_links + ' links · ' + a.num_fields + ' fields · ' + fmtDist(a.walk_dist_m) + ' · ' + fmtTime(a.duration_sec) +
        '</span></h3>' +
        '<div class="subtitle" style="margin-bottom:8px;">Route: ' + (stopsText || 'None') + '</div>' +
        '<div class="subcard"><h3>Key Loadout</h3>' + keyItems + '</div>' +
      '</div>';
    }).join("");
    const container = document.getElementById("agents-container");
    container.innerHTML = html;
    container.querySelectorAll(".agent-key-check").forEach(function (cb) {
      cb.addEventListener("change", function () {
        const key = cb.getAttribute("data-ak");
        if (cb.checked) state.agentKeys[key] = true;
        else delete state.agentKeys[key];
        saveState();
        renderAgentsTab();
      });
    });
  }

  function renderPortalsTab() {
    const q = (document.getElementById("portal-search").value || "").trim().toLowerCase();
    const filtered = PORTALS.filter(function (p) {
      if (!q) return true;
      return p.name.toLowerCase().indexOf(q) !== -1 || String(p.id) === q || ("#" + p.id) === q;
    });
    document.getElementById("portal-count-label").textContent = filtered.length + " of " + PORTALS.length + " portals";
    const rows = filtered.map(function (p) {
      const parkTag = p.off_road_warning
        ? ' <span class="tag tag-warn">Park &amp; walk (~' + Math.round(p.snap_dist_m) + ' m)</span>'
        : '';
      return '<tr class="clickable-row" data-inspect-portal="' + p.id + '">' +
        '<td class="num"><strong>' + p.id + '</strong></td>' +
        '<td>' + escapeHtml(p.name) + parkTag + '</td>' +
        '<td><code>' + p.lat.toFixed(6) + ', ' + p.lon.toFixed(6) + '</code></td>' +
        '<td class="num">' + p.keys_needed + '</td>' +
        '<td class="num">' + p.outgoing_links + '</td>' +
        '<td class="center">' + (p.sbul ? '<span class="tag tag-warn">Yes</span>' : 'No') + '</td>' +
        '<td><a href="' + escapeHtml(p.intel_url) + '" target="_blank" rel="noopener">Intel</a> &middot; <a href="' + escapeHtml(p.gmaps_url) + '" target="_blank" rel="noopener">Maps</a></td>' +
      '</tr>';
    }).join("");
    const container = document.getElementById("portals-container");
    container.innerHTML =
      '<div class="table-wrap"><table><thead><tr>' +
        '<th class="num">#</th><th>Portal</th><th>Coordinates</th><th class="num">Keys In</th><th class="num">Links Out</th><th class="center">SBUL</th><th>Map Links</th>' +
      '</tr></thead><tbody>' + rows + '</tbody></table></div>';
    container.querySelectorAll("[data-inspect-portal]").forEach(function (tr) {
      tr.addEventListener("click", function (ev) {
        if (ev.target && ev.target.tagName === "A") return;
        selectPortal(Number(tr.getAttribute("data-inspect-portal")));
      });
    });
  }

  // Event bindings
  document.getElementById("btn-theme").addEventListener("click", function () {
    const cur = document.documentElement.getAttribute("data-theme") === "light" ? "dark" : "light";
    applyTheme(cur);
  });
  document.getElementById("btn-print").addEventListener("click", function () { window.print(); });
  document.getElementById("btn-reset-checks").addEventListener("click", function () {
    if (!confirm("Reset all saved checklists for this plan?")) return;
    state = defaultState();
    saveState();
    renderLinkingList();
    renderPreparationTab();
    renderAgentsTab();
  });

  const mapBgCheckbox = document.getElementById("toggle-map-bg");
  const hasMapBg = !!(META.map_bg_data_uri || META.google_map_data_uri);
  if (hasMapBg) {
    mapBgCheckbox.checked = true;
    mapBgCheckbox.addEventListener("change", renderMap);
  } else {
    document.getElementById("wrap-toggle-map-bg").style.display = "none";
  }

  document.getElementById("toggle-ghost").addEventListener("change", renderMap);
  document.getElementById("toggle-route").checked = !!META.has_route_geometries;
  document.getElementById("toggle-route").addEventListener("change", renderMap);
  document.getElementById("toggle-names").addEventListener("change", renderMap);
  document.getElementById("zoom-in").addEventListener("click", function () {
    zoomLevel = Math.min(6, zoomLevel * 1.4);
    updateViewBox();
  });
  document.getElementById("zoom-out").addEventListener("click", function () {
    zoomLevel = Math.max(1, zoomLevel / 1.4);
    updateViewBox();
  });
  document.getElementById("zoom-reset").addEventListener("click", function () {
    zoomLevel = 1;
    viewCenter = { x: 320, y: 320 };
    updateViewBox();
  });

  (function initPan() {
    const svg = document.getElementById("plan-svg");
    svg.addEventListener("mousedown", function (ev) {
      if (zoomLevel <= 1 || ev.button !== 0) return;
      dragState = {
        startX: ev.clientX,
        startY: ev.clientY,
        centerX: viewCenter.x,
        centerY: viewCenter.y,
        moved: false
      };
      svg.classList.add("panning");
    });
    window.addEventListener("mousemove", function (ev) {
      if (!dragState) return;
      const dxPx = ev.clientX - dragState.startX;
      const dyPx = ev.clientY - dragState.startY;
      if (Math.hypot(dxPx, dyPx) > 4) {
        dragState.moved = true;
      }
      const rect = svg.getBoundingClientRect();
      const size = 640 / zoomLevel;
      const scaleX = size / Math.max(1, rect.width);
      const scaleY = size / Math.max(1, rect.height);
      viewCenter.x = dragState.centerX - dxPx * scaleX;
      viewCenter.y = dragState.centerY - dyPx * scaleY;
      updateViewBox();
    });
    window.addEventListener("mouseup", function () {
      if (!dragState) return;
      if (dragState.moved) {
        suppressNextClick = true;
        setTimeout(function () { suppressNextClick = false; }, 0);
      }
      svg.classList.remove("panning");
      dragState = null;
    });
  })();

  document.getElementById("step-first").addEventListener("click", function () { stopPlayback(); jumpToStep(0); });
  document.getElementById("step-prev").addEventListener("click", function () { stopPlayback(); jumpToStep(currentStep - 1); });
  document.getElementById("step-play").addEventListener("click", togglePlayback);
  document.getElementById("step-next").addEventListener("click", function () { stopPlayback(); jumpToStep(currentStep + 1); });
  document.getElementById("step-last").addEventListener("click", function () { stopPlayback(); jumpToStep(STEPS.length); });
  document.getElementById("step-slider").addEventListener("input", function (ev) {
    stopPlayback();
    jumpToStep(Number(ev.target.value));
  });
  document.getElementById("play-speed").addEventListener("change", function () {
    if (playTimer !== null) {
      stopPlayback();
      togglePlayback();
    }
  });

  document.querySelectorAll(".tab-btn").forEach(function (btn) {
    btn.addEventListener("click", function () {
      const targetId = btn.getAttribute("data-tab");
      document.querySelectorAll(".tab-btn").forEach(function (b) { b.classList.remove("active"); });
      document.querySelectorAll(".tab-pane").forEach(function (p) { p.classList.remove("active"); });
      btn.classList.add("active");
      document.getElementById(targetId).classList.add("active");
    });
  });

  document.getElementById("view-by-stop").addEventListener("click", function () {
    linkingViewMode = "stop";
    document.getElementById("view-by-stop").classList.add("active");
    document.getElementById("view-all-links").classList.remove("active");
    renderLinkingList();
  });
  document.getElementById("view-all-links").addEventListener("click", function () {
    linkingViewMode = "all";
    document.getElementById("view-all-links").classList.add("active");
    document.getElementById("view-by-stop").classList.remove("active");
    renderLinkingList();
  });

  document.getElementById("filter-remaining-keys").addEventListener("change", renderPreparationTab);
  document.getElementById("portal-search").addEventListener("input", renderPortalsTab);

  document.addEventListener("keydown", function (ev) {
    const tag = ev.target && ev.target.tagName ? ev.target.tagName.toUpperCase() : "";
    if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA" || tag === "BUTTON") return;
    if (ev.key === "ArrowLeft") {
      ev.preventDefault();
      stopPlayback();
      jumpToStep(currentStep - 1);
    } else if (ev.key === "ArrowRight") {
      ev.preventDefault();
      stopPlayback();
      jumpToStep(currentStep + 1);
    } else if (ev.key === " ") {
      ev.preventDefault();
      togglePlayback();
    }
  });

  // Initial render
  renderHeaderAndKpis();
  renderMap();
  renderPlaybackReadout();
  renderAgentFilterPills();
  renderLinkingList();
  renderPreparationTab();
  renderAgentsTab();
  renderPortalsTab();
})();
</script>
</body>
</html>
"""


def _html_escape_text(text):
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def render_html(data):
    """Render a 100% self-contained offline HTML5 report."""
    meta = data["meta"]
    accent_soft = (
        "rgba(0, 168, 255, 0.14)" if meta["res_colors"] else "rgba(0, 217, 100, 0.14)"
    )
    safe_json = (
        json.dumps(data, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    page_title = _html_escape_text("{0} — Maxfield Plan".format(meta["title"]))
    html = _HTML_TEMPLATE.replace("__PAGE_TITLE__", page_title)
    html = html.replace("__ACCENT_COLOR__", meta["accent_color"])
    html = html.replace("__ACCENT_SOFT__", accent_soft)
    html = html.replace("__PLAN_JSON__", safe_json)
    return html
