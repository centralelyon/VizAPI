import csv
import io
import json
import os
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path


MAX_UPLOAD = 100 * 1024 * 1024
MAX_OUTPUT = 256 * 1024 * 1024

GTFS_SLOT = threading.BoundedSemaphore(1)


class GtfsBusyError(Exception):
    pass



def _csv_rows(archive, name):
    with archive.open(name) as file:
        text = io.TextIOWrapper(file, encoding="utf-8-sig", newline="")
        yield from csv.DictReader(text)


def _read_csv_from_zip(archive, name):
    return list(_csv_rows(archive, name))


def _write_csv_to_zip(output_zip, name, rows, fieldnames):
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)

    output_zip.writestr(
        name,
        buffer.getvalue().encode("utf-8"),
    )


def _copy_selected_rows(source, destination, name, key, selected, collect=None):
    values = set()
    with source.open(name) as raw, io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as text:
        reader = csv.reader(text)
        header = next(reader, None)
        if not header:
            return values
        key_index = header.index(key)
        value_index = header.index(collect) if collect else None
        with destination.open(name, "w") as output, io.TextIOWrapper(output, encoding="utf-8", newline="") as filtered:
            writer = csv.writer(filtered)
            writer.writerow(header)
            for row in reader:
                if row and row[key_index] in selected:
                    writer.writerow(row)
                    if collect and row[value_index]:
                        values.add(row[value_index])
    return values


def filter_gtfs(input_path, output_path, selected_route_ids):
    selected_route_ids = set(str(x) for x in selected_route_ids)

    with zipfile.ZipFile(input_path, "r") as source, zipfile.ZipFile(
        output_path, "w", compression=zipfile.ZIP_DEFLATED
    ) as destination:
        routes = _read_csv_from_zip(source, "routes.txt")
        trips = _read_csv_from_zip(source, "trips.txt")
        stops = _read_csv_from_zip(source, "stops.txt")

        # 1. routes
        filtered_routes = [
            row for row in routes
            if row.get("route_id") in selected_route_ids
        ]

        if not filtered_routes:
            raise ValueError("None of the selected routes exist in routes.txt")

        # 2. trips
        filtered_trips = [
            row for row in trips
            if row.get("route_id") in selected_route_ids
        ]

        trip_ids = {
            row.get("trip_id")
            for row in filtered_trips
            if row.get("trip_id")
        }

        shape_ids = {
            row.get("shape_id")
            for row in filtered_trips
            if row.get("shape_id")
        }

        service_ids = {
            row.get("service_id")
            for row in filtered_trips
            if row.get("service_id")
        }

        # 3. stop_times
        stop_ids = _copy_selected_rows(
            source, destination, "stop_times.txt", "trip_id", trip_ids, collect="stop_id"
        )
        streamed = {"stop_times.txt"}

        stop_by_id = {
            row.get("stop_id"): row
            for row in stops
            if row.get("stop_id")
        }

        def station_root(stop_id):
            """Return the top-level parent of a stop without using stop names."""
            current = stop_id
            visited = set()

            while current and current not in visited:
                visited.add(current)

                stop = stop_by_id.get(current)

                if not stop:
                    break

                parent_id = stop.get("parent_station")

                if not parent_id:
                    break

                current = parent_id

            return current


        # Find the station complexes used by the selected trips.
        selected_station_roots = {
            station_root(stop_id)
            for stop_id in stop_ids
            if stop_id in stop_by_id
        }

        selected_station_roots.discard(None)
        selected_station_roots.discard("")

        for stop_id in stop_by_id:
            if station_root(stop_id) in selected_station_roots:
                stop_ids.add(stop_id)

        pathways = []

        if "pathways.txt" in source.namelist():
            pathways = _read_csv_from_zip(source, "pathways.txt")

            changed = True

            while changed:
                changed = False

                for pathway in pathways:
                    from_stop_id = pathway.get("from_stop_id")
                    to_stop_id = pathway.get("to_stop_id")

                    if (
                        from_stop_id in stop_ids
                        or to_stop_id in stop_ids
                    ):
                        for pathway_stop_id in (
                            from_stop_id,
                            to_stop_id,
                        ):
                            if (
                                pathway_stop_id
                                and pathway_stop_id in stop_by_id
                                and pathway_stop_id not in stop_ids
                            ):
                                stop_ids.add(pathway_stop_id)
                                changed = True

        # Pathways can reach stops outside the selected station complexes.
        # Keep their parent chain so stops.txt retains valid station references.
        pending = list(stop_ids)
        while pending:
            parent_id = stop_by_id[pending.pop()].get("parent_station")
            if parent_id and parent_id not in stop_ids:
                stop_ids.add(parent_id)
                pending.append(parent_id)

        filtered_stops = [
            row for row in stops
            if row.get("stop_id") in stop_ids
]
        replacements = {
            "routes.txt": filtered_routes,
            "trips.txt": filtered_trips,
            "stops.txt": filtered_stops,
        }
        if pathways:
            replacements["pathways.txt"] = [
                row for row in pathways
                if row.get("from_stop_id") in stop_ids
                and row.get("to_stop_id") in stop_ids
            ]
        if "levels.txt" in source.namelist():
            levels = _read_csv_from_zip(source, "levels.txt")

            used_level_ids = {
                row.get("level_id")
                for row in filtered_stops
                if row.get("level_id")
            }

            replacements["levels.txt"] = [
                row for row in levels
                if row.get("level_id") in used_level_ids
            ]
        for pathway in replacements.get("pathways.txt", []):
            from_stop_id = pathway.get("from_stop_id")
            to_stop_id = pathway.get("to_stop_id")

            if from_stop_id not in stop_ids:
                raise ValueError(
                    f"pathways.txt references missing from_stop_id: "
                    f"{from_stop_id}"
                )

            if to_stop_id not in stop_ids:
                raise ValueError(
                    f"pathways.txt references missing to_stop_id: "
                    f"{to_stop_id}"
                )

        # Optional files that also depend on the selected network
        if "shapes.txt" in source.namelist():
            _copy_selected_rows(source, destination, "shapes.txt", "shape_id", shape_ids)
            streamed.add("shapes.txt")

        if "frequencies.txt" in source.namelist():
            frequencies = _read_csv_from_zip(source, "frequencies.txt")
            replacements["frequencies.txt"] = [
                row for row in frequencies
                if row.get("trip_id") in trip_ids
            ]
            
        if "transfers.txt" in source.namelist():
            transfers = _read_csv_from_zip(source, "transfers.txt")

            replacements["transfers.txt"] = [
                row for row in transfers
                if row.get("from_stop_id") in stop_ids
                and row.get("to_stop_id") in stop_ids
            ]

        if "calendar.txt" in source.namelist():
            calendar = _read_csv_from_zip(source, "calendar.txt")
            replacements["calendar.txt"] = [
                row for row in calendar
                if row.get("service_id") in service_ids
            ]

        if "calendar_dates.txt" in source.namelist():
            calendar_dates = _read_csv_from_zip(source, "calendar_dates.txt")
            replacements["calendar_dates.txt"] = [
                row for row in calendar_dates
                if row.get("service_id") in service_ids
            ]

        for info in source.infolist():
            name = info.filename
            if name in streamed:
                continue

            if name in replacements:
                rows = replacements[name]

                # Preserve original columns
                with source.open(name) as stream:
                    with io.TextIOWrapper(stream, encoding="utf-8-sig", newline="") as text:
                        fieldnames = next(csv.reader(text), None)
                if not fieldnames:
                    continue

                _write_csv_to_zip(
                    destination,
                    name,
                    rows,
                    fieldnames,
                )

            else:
                destination.writestr(
                    info,
                    source.read(name),
                )


def list_gtfs_routes(path):
    try:
        with zipfile.ZipFile(path) as archive:
            if "routes.txt" not in archive.namelist():
                raise ValueError("GTFS ZIP does not contain routes.txt")

            with archive.open("routes.txt") as file:
                text = io.TextIOWrapper(file, encoding="utf-8-sig", newline="")
                reader = csv.DictReader(text)

                routes = []

                for row in reader:
                    routes.append(
                        {
                            "route_id": row.get("route_id", ""),
                            "route_short_name": row.get("route_short_name", ""),
                            "route_name": row.get("route_short_name") or row.get("route_long_name") or row.get("route_id", ""),
                            "route_long_name": row.get("route_long_name", ""),
                            "route_type": row.get("route_type", ""),
                            "route_color": row.get("route_color", ""),
                            "route_text_color": row.get("route_text_color", ""),
                        }
                    )

                stops = {row["stop_id"]: row.get("stop_name", row["stop_id"]) for row in _read_csv_from_zip(archive, "stops.txt")}
                trips = _read_csv_from_zip(archive, "trips.txt")
                first_trip = {}
                for trip in sorted(trips, key=lambda row: (row.get("direction_id", ""), row["trip_id"])):
                    first_trip.setdefault(trip["route_id"], trip["trip_id"])
                route_by_trip = {trip: route for route, trip in first_trip.items()}
                termini = {}
                for stop in _csv_rows(archive, "stop_times.txt"):
                    route = route_by_trip.get(stop["trip_id"])
                    if route is None:
                        continue
                    item = (int(stop["stop_sequence"]), stops.get(stop["stop_id"], stop["stop_id"]))
                    if route not in termini:
                        termini[route] = [item, item]
                    else:
                        termini[route] = [min(termini[route][0], item), max(termini[route][1], item)]
                for route in routes:
                    if route["route_id"] in termini:
                        first, last = termini[route["route_id"]]
                        route.update(start=first[1], end=last[1])
                    if route["route_color"]:
                        route["color"] = "#" + route["route_color"].lstrip("#")
                return {"routes": routes}

    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid ZIP archive") from exc
        
def run_gtfs(path, selected_route_ids=None):
    if not GTFS_SLOT.acquire(blocking=False):
        raise GtfsBusyError("GTFS conversion is busy")

    try:
        return _run_gtfs(
            path,
            selected_route_ids,
        )
    finally:
        GTFS_SLOT.release()

def _canonicalize_stations(graph, stops):
    # Platform IDs can differ across route imports; parent_station is shared.
    parents = {row["stop_id"]: row.get("parent_station", "") for row in stops}

    def station_id(stop_id):
        seen = set()
        while parents.get(stop_id) and stop_id not in seen:
            seen.add(stop_id)
            stop_id = parents[stop_id]
        return stop_id

    for feature in graph["features"]:
        props = feature.get("properties") or {}
        if props.get("station_id"):
            props["station_id"] = station_id(props["station_id"])
    for route in graph["transitMapDirections"]["routes"]:
        for pattern in route["patterns"]:
            for stop in pattern["orderedStops"]:
                stop["stopId"] = station_id(stop["stopId"])


def _run_gtfs(path, selected_route_ids=None):

    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())

            required = {
                "stops.txt",
                "routes.txt",
                "trips.txt",
                "stop_times.txt",
            }

            if not required.issubset(names):
                raise ValueError(
                    "GTFS ZIP must contain stops.txt, routes.txt, "
                    "trips.txt and stop_times.txt at its root"
                )

            if (
                sum(info.file_size for info in archive.infolist())
                > 1024 * 1024 * 1024
            ):
                raise ValueError("Uncompressed GTFS exceeds 1 GB")

    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid ZIP archive") from exc


    # filtered.zip   -> filtered GTFS, if routes were selected
    # raw.json       -> output of gtfs2graph
    # topo.json      -> output of topo
    with tempfile.TemporaryDirectory() as directory:
        directory = Path(directory)

        raw = directory / "raw.json"
        topo = directory / "topo.json"

        # By default use the original GTFS ZIP
        gtfs_input = Path(path)

        if selected_route_ids:
            filtered_gtfs = directory / "filtered.zip"

            filter_gtfs(
                input_path=path,
                output_path=filtered_gtfs,
                selected_route_ids=selected_route_ids,
            )

            gtfs_input = filtered_gtfs

        # gtfs2graph versions can emit process-local (0x...) line IDs and
        # aggregate by display name. Carry an exact ID token through conversion;
        # restore the user-facing labels afterwards. No name-based inference.
        with zipfile.ZipFile(gtfs_input) as archive:
            original_routes = _read_csv_from_zip(archive, "routes.txt")
            tokens = {"__transitmap_gtfs_" + row["route_id"].encode("utf-8").hex(): row
                      for row in original_routes}
            tagged = directory / "identified.zip"
            with zipfile.ZipFile(tagged, "w", compression=zipfile.ZIP_DEFLATED) as output:
                for info in archive.infolist():
                    if info.filename != "routes.txt":
                        output.writestr(info, archive.read(info.filename))
                fields = list(original_routes[0])
                for key in ("route_short_name", "route_long_name"):
                    if key not in fields:
                        fields.append(key)
                rows = [{**row, "route_short_name": token, "route_long_name": token}
                        for token, row in tokens.items()]
                _write_csv_to_zip(output, "routes.txt", rows, fields)
        conversion_input = tagged

        stages = [
            (
                [
                    os.environ.get(
                        "GTFS2GRAPH_BIN",
                        "/usr/local/bin/gtfs2graph",
                    ),
                    str(conversion_input),
                ],
                None,
                raw,
            ),
            (
                [
                    os.environ.get(
                        "TOPO_BIN",
                        "/usr/local/bin/topo",
                    )
                ],
                raw,
                topo,
            ),
        ]

        for command, source, destination in stages:
            with (
                open(source, "rb")
                if source
                else open(os.devnull, "rb")
            ) as stdin, open(
                destination,
                "wb",
            ) as stdout, tempfile.TemporaryFile() as stderr:

                result = subprocess.run(
                    command,
                    stdin=stdin,
                    stdout=stdout,
                    stderr=stderr,
                    timeout=600,
                    check=False,
                )

                if result.returncode:
                    stderr.seek(
                        max(
                            0,
                            stderr.tell() - 3000,
                        )
                    )

                    error_text = stderr.read().decode(
                        errors="replace"
                    )

                    raise RuntimeError(
                        f"{Path(command[0]).name} failed: "
                        f"{error_text}"
                    )

            if destination.stat().st_size > MAX_OUTPUT:
                raise RuntimeError(
                    "Conversion output exceeds 256 MB"
                )

        try:
            graph = json.loads(
                topo.read_text(
                    encoding="utf-8"
                )
            )

            if (
                not isinstance(graph, dict)
                or graph.get("type") != "FeatureCollection"
                or not graph.get("features")
            ):
                raise ValueError("Empty network")

        except ValueError as exc:
            raise RuntimeError(
                "topo did not return a valid network GeoJSON"
            ) from exc

        # Capture original identifiers before graph conversion/simplification loses
        # direction and traversal. Python only decodes CSV; C++ orders and groups.
        from app.modules.decaligne_code.edit_sessions import core_call
        columns = {
            "trips": ("route_id", "trip_id", "direction_id", "shape_id"),
            "stops": ("stop_id", "stop_name", "stop_lon", "stop_lat"),
            "stop_times": ("trip_id", "stop_id", "stop_sequence", "shape_dist_traveled"),
            "shapes": ("shape_id", "shape_pt_lon", "shape_pt_lat", "shape_pt_sequence", "shape_dist_traveled"),
        }
        from .timeline import read_tables, pack
        with zipfile.ZipFile(gtfs_input) as archive:
            schedule_tables = read_tables(archive)
            tables = {
                name: [{key: row.get(key, "") for key in keys}
                       for row in ([dict(zip(schedule_tables[name]["columns"], row)) for row in schedule_tables[name]["rows"]]
                                   if name in schedule_tables else _read_csv_from_zip(archive, name + ".txt"))]
                if name + ".txt" in archive.namelist() else []
                for name, keys in columns.items()
            }
        graph["transitMapTimetable"] = pack(schedule_tables)
        graph["transitMapDirections"] = core_call({
            "op": "gtfs-patterns", "tables": tables,
        })["directionalData"]
        originals_by_id = {row["route_id"]: row for row in original_routes}
        for feature in graph["features"]:
            for line in (feature.get("properties") or {}).get("lines", []):
                original = tokens.get(line.get("label")) or tokens.get(line.get("name"))
                if original is None:
                    original = originals_by_id.get(str(line.get("id", "")))
                if original is None:
                    raise RuntimeError("GTFS converter did not preserve the route identity token")
                name = original.get("route_short_name") or original.get("route_long_name") or original["route_id"]
                line.update(id=original["route_id"], name=name, label=name)
        with zipfile.ZipFile(path) as archive:
            _canonicalize_stations(graph, _read_csv_from_zip(archive, "stops.txt"))
        return graph
