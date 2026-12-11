#include "obs/region_deformation.h"
#include <algorithm>
#include <cmath>
#include <limits>
#include <map>
#include <unordered_map>
#include <unordered_set>
#include <stdexcept>
namespace RegionDeformation {
double polygonAreaSigned(const std::vector<Point> &poly) {
    if (poly.size() < 3)
        return 0.0;
    double accum = 0.0;
    for (size_t i = 0, j = poly.size() - 1; i < poly.size(); j = i++) {
        accum += (poly[j].x * poly[i].y - poly[i].x * poly[j].y);
    }
    return 0.5 * accum;
}

static Point polygonCentroid(const std::vector<Point> &poly) {
    Point c{0.0, 0.0};
    if (poly.empty())
        return c;
    for (const auto &p : poly) {
        c.x += p.x;
        c.y += p.y;
    }
    c.x /= (double)poly.size();
    c.y /= (double)poly.size();
    return c;
}

static std::vector<FaceInfo> buildRouteFaces(const Shape &shape) {
    std::vector<FaceInfo> faces;
    const int n = (int)shape.nodes.size();
    if (n <= 2)
        return faces;

    std::vector<std::vector<int>> adj(n);
    std::unordered_set<long long> seenEdge;
    for (const auto &route : shape.routes) {
        if (route.isObstacle)
            continue;
        for (int segIndex : route.segmentIndices) {
            if (segIndex < 0 || segIndex >= (int)shape.segments.size())
                continue;
            const auto &seg = shape.segments[segIndex];
            if (seg.a < 0 || seg.b < 0 || seg.a >= n || seg.b >= n || seg.a == seg.b)
                continue;
            const int lo = std::min(seg.a, seg.b);
            const int hi = std::max(seg.a, seg.b);
            const long long key = ((long long)lo << 32) | (unsigned int)hi;
            if (seenEdge.count(key))
                continue;
            seenEdge.insert(key);
            adj[seg.a].push_back(seg.b);
            adj[seg.b].push_back(seg.a);
        }
    }

    std::vector<std::unordered_map<int, int>> nextCw(n);
    for (int i = 0; i < n; ++i) {
        auto &nb = adj[i];
        if (nb.empty())
            continue;
        std::sort(nb.begin(), nb.end(), [&](int lhs, int rhs) {
            const Point &p = shape.nodes[i].pos;
            const Point &a = shape.nodes[lhs].pos;
            const Point &b = shape.nodes[rhs].pos;
            return std::atan2(a.y - p.y, a.x - p.x) < std::atan2(b.y - p.y, b.x - p.x);
        });
        for (int k = 0; k < (int)nb.size(); ++k) {
            const int prev = nb[(k - 1 + (int)nb.size()) % (int)nb.size()];
            const int curr = nb[k];
            nextCw[i][curr] = prev;
        }
    }

    std::unordered_set<long long> usedHalfEdges;
    auto halfEdgeKey = [](int u, int v) -> long long { return ((long long)u << 32) | (unsigned int)v; };

    for (int u = 0; u < n; ++u) {
        for (int v : adj[u]) {
            const long long startKey = halfEdgeKey(u, v);
            if (usedHalfEdges.count(startKey))
                continue;
            if (!nextCw[v].count(u))
                continue;

            std::vector<int> faceNodes;
            int a = u;
            int b = v;
            bool closed = false;
            for (int guard = 0; guard < n * 8; ++guard) {
                const long long hk = halfEdgeKey(a, b);
                if (usedHalfEdges.count(hk))
                    break;
                usedHalfEdges.insert(hk);
                faceNodes.push_back(a);

                auto it = nextCw[b].find(a);
                if (it == nextCw[b].end())
                    break;
                const int c = it->second;
                a = b;
                b = c;
                if (a == u && b == v) {
                    closed = true;
                    break;
                }
            }
            if (!closed || faceNodes.size() < 3)
                continue;

            // A dead-end is traversed out and back in the same face. It
            // must not abort the half-edge walk or become a contour anchor.
            bool trimmed = true;
            while (trimmed && faceNodes.size() > 2) {
                trimmed = false;
                for (size_t k = 0; k < faceNodes.size(); ++k) {
                    size_t next = (k + 1) % faceNodes.size(),
                           prev = (k + faceNodes.size() - 1) % faceNodes.size();
                    if (faceNodes[prev] != faceNodes[next])
                        continue;
                    if (next == 0) {
                        faceNodes.erase(faceNodes.begin() + k);
                        faceNodes.erase(faceNodes.begin());
                    } else {
                        faceNodes.erase(faceNodes.begin() + next);
                        faceNodes.erase(faceNodes.begin() + k);
                    }
                    trimmed = true;
                    break;
                }
            }
            FaceInfo face;
            face.nodeLoop = std::move(faceNodes);
            face.polygon.reserve(face.nodeLoop.size());
            for (int nodeIndex : face.nodeLoop) {
                if (nodeIndex < 0 || nodeIndex >= n)
                    continue;
                face.polygon.push_back(shape.nodes[nodeIndex].pos);
            }
            if (face.polygon.size() < 3)
                continue;
            const double signedArea = polygonAreaSigned(face.polygon);
            face.area = std::abs(signedArea);
            if (face.area <= 1e-6)
                continue;
            if (signedArea < 0.0)
                continue; // skip exterior face

            faces.push_back(std::move(face));
        }
    }
    return faces;
}

Point sub(Point a, Point b) { return {a.x - b.x, a.y - b.y}; }
double dot(Point a, Point b) { return a.x * b.x + a.y * b.y; }
Point lerp(Point a, Point b, double t) { return {a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t}; }
double cross(Point a, Point b, Point c) { return (b.x - a.x) * (c.y - a.y) - (b.y - a.y) * (c.x - a.x); }

// The desktop view boundary closes perimeter cells. Use virtual frame edges
// only for face discovery: they never enter Shape, rendering, or export.
static void addFrame(Shape &framed) {
    double x0 = 1e30, y0 = 1e30, x1 = -1e30, y1 = -1e30;
    for (auto n : framed.nodes) {
        x0 = std::min(x0, n.pos.x);
        x1 = std::max(x1, n.pos.x);
        y0 = std::min(y0, n.pos.y);
        y1 = std::max(y1, n.pos.y);
    }
    if (x1 - x0 < 1e-6) {
        x0 -= 100;
        x1 += 100;
    }
    if (y1 - y0 < 1e-6) {
        y0 -= 100;
        y1 += 100;
    }
    for (Point p : std::vector<Point>{{x0, y0}, {x1, y0}, {x1, y1}, {x0, y1}}) {
        bool exists = false;
        for (auto n : framed.nodes)
            if (std::hypot(n.pos.x - p.x, n.pos.y - p.y) < 1e-6) {
                exists = true;
                break;
            }
        if (!exists) {
            ShapeNode n;
            n.pos = p;
            framed.nodes.push_back(n);
        }
    }
    ShapeRoute frame;
    frame.id = "region-cell-frame";
    for (int side = 0; side < 4; ++side) {
        std::vector<int> ns;
        for (int i = 0; i < int(framed.nodes.size()); ++i) {
            auto p = framed.nodes[i].pos;
            if (std::abs((side % 2 ? p.x : p.y) - (side == 0   ? y0
                                                   : side == 1 ? x1
                                                   : side == 2 ? y1
                                                               : x0)) < 1e-6)
                ns.push_back(i);
        }
        std::sort(ns.begin(), ns.end(), [&](int a, int b) {
            return side % 2 ? framed.nodes[a].pos.y < framed.nodes[b].pos.y
                            : framed.nodes[a].pos.x < framed.nodes[b].pos.x;
        });
        for (size_t i = 1; i < ns.size(); ++i) {
            frame.segmentIndices.push_back(framed.segments.size());
            framed.segments.push_back({ns[i - 1], ns[i]});
        }
    }
    framed.routes.push_back(frame);
}

std::vector<FaceInfo> cells(const Shape &shape) {
    Shape framed = shape;
    addFrame(framed);
    return buildRouteFaces(framed);
}

Point center(const std::vector<Point> &poly) {
    double area = 0;
    Point c{};
    for (size_t i = 0; i < poly.size(); ++i) {
        auto a = poly[i], b = poly[(i + 1) % poly.size()];
        double k = a.x * b.y - b.x * a.y;
        area += k;
        c.x += (a.x + b.x) * k;
        c.y += (a.y + b.y) * k;
    }
    if (std::abs(area) > 1e-8) {
        c.x /= 3 * area;
        c.y /= 3 * area;
        if (Geometry::pointInPolygon(c, poly))
            return c;
    }
    c = polygonCentroid(poly);
    if (Geometry::pointInPolygon(c, poly))
        return c;
    for (size_t i = 0; i < poly.size(); ++i) {
        auto p = lerp(poly[i], poly[(i + 1) % poly.size()], 0.5);
        p = lerp(p, c, 0.01);
        if (Geometry::pointInPolygon(p, poly))
            return p;
    }
    return c;
}
double segmentDistance(Point p, Point a, Point b) {
    Point edge = sub(b, a);
    double length2 = dot(edge, edge);
    double t = length2 ? std::clamp(dot(sub(p, a), edge) / length2, 0.0, 1.0) : 0;
    Point q = lerp(a, b, t);
    return std::hypot(p.x - q.x, p.y - q.y);
}

double boundaryDistance(Point p, const std::vector<Point> &ring) {
    double best = std::numeric_limits<double>::infinity();
    for (size_t i = 0; i < ring.size(); ++i)
        best = std::min(best, segmentDistance(p, ring[i], ring[(i + 1) % ring.size()]));
    return best;
}
using Ring = std::vector<Point>;
using EdgeKey = std::pair<int, int>;
constexpr double regionClearance = 0.01; // canvas units, also covers CRS round-off

bool touches(Point p, const Ring &ring) {
    return Geometry::pointInPolygon(p, ring) || boundaryDistance(p, ring) <= regionClearance;
}

bool touches(Point a, Point b, const std::vector<Ring> &rings) {
    if (segmentIntersectsAnyRegionPolygonInterior(a, b, rings))
        return true;
    for (const auto &ring : rings)
        for (Point vertex : ring)
            if (segmentDistance(vertex, a, b) <= regionClearance)
                return true;
    return false;
}

// Distances in the dual graph count shared edges, including a split boundary
// made of several segments. Cells that only meet at a station are not neighbors.
struct CellGraph {
    std::vector<FaceInfo> faces;
    std::vector<std::vector<int>> neighbors;
    std::vector<std::vector<int>> branches;

    explicit CellGraph(const Shape &shape)
        : faces(buildRouteFaces(shape)), neighbors(faces.size()), branches(shape.nodes.size()) {
        std::map<EdgeKey, int> owners;
        for (int i = 0; i < int(faces.size()); ++i) {
            const auto &loop = faces[i].nodeLoop;
            for (size_t j = 0; j < loop.size(); ++j) {
                auto [it, first] = owners.emplace(std::minmax(loop[j], loop[(j + 1) % loop.size()]), i);
                if (!first && it->second != i) {
                    neighbors[i].push_back(it->second);
                    neighbors[it->second].push_back(i);
                }
            }
        }
        for (const auto &edge : shape.segments) {
            if (owners.count(std::minmax(edge.a, edge.b)))
                continue;
            branches[edge.a].push_back(edge.b);
            branches[edge.b].push_back(edge.a);
        }
    }
};

void spreadTwoRings(std::vector<int> &depth, const std::vector<std::vector<int>> &adjacent) {
    for (int layer = 0; layer < 2; ++layer)
        for (size_t i = 0; i < depth.size(); ++i)
            if (depth[i] == layer)
                for (int j : adjacent[i])
                    depth[j] = std::min(depth[j], layer + 1);
}

namespace {
Point add(Point a, Point b) { return {a.x + b.x, a.y + b.y}; }
Point times(Point a, double s) { return {a.x * s, a.y * s}; }
double norm(Point p) { return std::hypot(p.x, p.y); }

int containingCell(Point p, const CellGraph &graph) {
    int selected = -1;
    for (int i = 0; i < int(graph.faces.size()); ++i) {
        const auto &face = graph.faces[i];
        if ((selected < 0 || face.area < graph.faces[selected].area) &&
            (Geometry::pointInPolygon(p, face.polygon) || boundaryDistance(p, face.polygon) < 1e-8))
            selected = i;
    }
    return selected;
}

struct EdgeMotion {
    int a, b;
    Point direction;
    double minChange;
    Point correction{};
};

// Minimize squared deviations from the propagation targets plus squared
// segment length changes. Each edge proximal update projects the relative
// motion onto its original axis and shrinks its longitudinal component.
// Dykstra corrections retain the other edges' constraints at shared nodes.
void solveMotion(std::vector<Point> &motion, const std::vector<int> &depth, const Shape &original,
                 const std::vector<Point> &start, double growth = 0) {
    std::vector<EdgeMotion> edges;
    for (const auto &e : original.segments) {
        if ((depth[e.a] == 0 || depth[e.a] == 3) && (depth[e.b] == 0 || depth[e.b] == 3))
            continue;
        Point d = sub(original.nodes[e.b].pos, original.nodes[e.a].pos);
        double length = norm(d);
        Point axis = length ? times(d, 1 / length) : Point{};
        double span = dot(sub(start[e.b], start[e.a]), axis);
        // Keep a small positive span along the original axis at the trial scale.
        double minChange = growth ? (std::min(regionClearance, span * 0.01) - span) / growth
                                  : -std::numeric_limits<double>::infinity();
        edges.push_back({e.a, e.b, axis, minChange});
    }
    for (int pass = 0; pass < 12000; ++pass) {
        double largest = 0;
        for (auto &e : edges) {
            const int a = depth[e.a] == 1 || depth[e.a] == 2;
            const int b = depth[e.b] == 1 || depth[e.b] == 2;
            Point relative = add(sub(motion[e.b], motion[e.a]), times(e.correction, a + b));
            Point projected = times(e.direction, std::max(e.minChange, dot(relative, e.direction) / (1 + a + b)));
            Point correction = times(sub(relative, projected), 1.0 / (a + b));
            Point change = sub(correction, e.correction);
            if (a)
                motion[e.a] = add(motion[e.a], change);
            if (b)
                motion[e.b] = sub(motion[e.b], change);
            largest = std::max(largest, norm(change));
            e.correction = correction;
        }
        if (largest < 1e-10)
            return;
    }
}

struct Placement {
    Ring ring;
    int cell;
};

bool fits(const Shape &shape, const CellGraph &graph, const Placement &region, size_t realNodes,
          size_t realEdges) {
    const std::vector<Ring> rings{region.ring};
    if (region.cell >= 0) {
        Ring boundary;
        for (int i : graph.faces[region.cell].nodeLoop)
            boundary.push_back(shape.nodes[i].pos);
        for (Point p : region.ring)
            if (!Geometry::pointInPolygon(p, boundary))
                return false;
        for (size_t i = 0; i < boundary.size(); ++i)
            if (touches(boundary[i], boundary[(i + 1) % boundary.size()], rings))
                return false;
    }
    for (size_t i = 0; i < realNodes; ++i)
        if (touches(shape.nodes[i].pos, region.ring))
            return false;
    for (size_t i = 0; i < realEdges; ++i) {
        const auto &e = shape.segments[i];
        if (touches(shape.nodes[e.a].pos, shape.nodes[e.b].pos, rings))
            return false;
    }
    return true;
}

void expand(Shape &layout, const Shape &original, const CellGraph &graph,
            const std::vector<Placement> &regions) {
    const auto &region = regions.back();
    auto fitsRegion = [&](const Placement &r) {
        return fits(layout, graph, r, original.nodes.size(), original.segments.size());
    };
    if (fitsRegion(region))
        return;
    if (region.cell < 0)
        throw std::invalid_argument("Region center lies outside the network cells");

    std::vector<int> cellDepth(graph.faces.size(), 3), depth(layout.nodes.size(), 3);
    cellDepth[region.cell] = 0;
    spreadTwoRings(cellDepth, graph.neighbors);
    Ring source;
    for (int i : graph.faces[region.cell].nodeLoop)
        source.push_back(layout.nodes[i].pos);
    for (size_t i = 0; i < graph.faces.size(); ++i)
        for (int node : graph.faces[i].nodeLoop)
            depth[node] = std::min(depth[node], cellDepth[i]);
    for (size_t i = 0; i < original.nodes.size(); ++i)
        if (Geometry::pointInPolygon(layout.nodes[i].pos, source))
            depth[i] = 0;
    spreadTwoRings(depth, graph.branches);

    const Point middle = center(source);
    Point pivot = middle;
    // A station or track through the pivot cannot be cleared by scaling
    // around that point. Keep the chosen cell and use an interior pivot.
    auto clearance = [&](Point p) {
        double gap = boundaryDistance(p, source);
        for (size_t i = 0; i < original.nodes.size(); ++i)
            gap = std::min(gap, norm(sub(p, layout.nodes[i].pos)));
        for (const auto &e : original.segments)
            gap = std::min(gap, segmentDistance(p, layout.nodes[e.a].pos, layout.nodes[e.b].pos));
        return gap;
    };
    if (!Geometry::pointInPolygon(pivot, source) || clearance(pivot) <= regionClearance) {
        double best = 0;
        for (Point corner : source) {
            Point p = lerp(middle, corner, 0.25);
            if (!Geometry::pointInPolygon(p, source))
                continue;
            double gap = clearance(p);
            if (gap > best) {
                best = gap;
                pivot = p;
            }
        }
    }

    std::vector<Point> motion(depth.size()), start;
    Point reach{};
    for (Point p : source) {
        reach.x = std::max(reach.x, std::abs(p.x - pivot.x));
        reach.y = std::max(reach.y, std::abs(p.y - pivot.y));
    }
    for (size_t i = 0; i < depth.size(); ++i) {
        Point p = layout.nodes[i].pos;
        start.push_back(p);
        Point d = sub(p, pivot);
        if (depth[i] == 0)
            motion[i] = d;
        else if (depth[i] < 3)
            motion[i] = times({std::clamp(d.x, -reach.x, reach.x), std::clamp(d.y, -reach.y, reach.y)},
                              std::pow(0.25, depth[i]));
    }
    const auto target = motion;
    solveMotion(motion, depth, original, start);
    double limit = 1e8;
    for (const auto &e : original.segments) {
        Point d = sub(start[e.b], start[e.a]);
        double slope = dot(d, sub(motion[e.b], motion[e.a]));
        if (slope < 0)
            limit = std::min(limit, (1 - 1e-9) * dot(d, d) / -slope);
    }
    auto setScale = [&](double growth) {
        for (size_t i = 0; i < start.size(); ++i)
            layout.nodes[i].pos = add(start[i], times(motion[i], growth));
    };
    double low = 0, high = std::min(1.0, limit);
    for (;;) {
        setScale(high);
        if (fitsRegion(region))
            break;
        low = high;
        if (high < limit) {
            high = std::min(high * 2, limit);
            continue;
        }
        // At the first compressed edge, redistribute motion among free endpoints.
        // The source cell and the outer boundary keep their prescribed motion.
        if (high >= 1e8)
            throw std::invalid_argument("Region does not fit within its local cell neighborhood");
        high = std::min(1e8, std::max(1.0, high * 2));
        motion = target;
        solveMotion(motion, depth, original, start, high);
        limit = high;
        low = 0; // the new displacement field has a different feasible interval
    }
    for (int i = 0; i < 40; ++i) {
        double middle = (low + high) / 2;
        setScale(middle);
        if (fitsRegion(region))
            high = middle;
        else
            low = middle;
    }
    setScale(high);
    for (const auto &r : regions)
        if (!fitsRegion(r))
            throw std::invalid_argument("Expansion would overlap another region");
    for (const auto &e : original.segments) {
        Point d = sub(original.nodes[e.b].pos, original.nodes[e.a].pos);
        Point v = sub(layout.nodes[e.b].pos, layout.nodes[e.a].pos);
        if (norm(d) == 0 ? norm(v) > 1e-9
                         : dot(d, v) <= 0 || std::abs(d.x * v.y - d.y * v.x) > 1e-9 * norm(d) * norm(v))
            throw std::invalid_argument("Local expansion cannot preserve segment directions");
    }
}
} // namespace

void apply(Shape &shape, const Region &region) {
    std::vector<Ring> rings;
    buildRegionPolygons(region, rings);
    if (rings.empty() || shape.nodes.empty())
        return;
    Shape layout = shape;
    addFrame(layout);
    const CellGraph graph(layout);
    std::vector<Placement> regions;
    for (const auto &ring : rings) {
        regions.push_back({ring, containingCell(center(ring), graph)});
        expand(layout, shape, graph, regions);
    }
    for (size_t i = 0; i < shape.nodes.size(); ++i)
        shape.nodes[i].pos = layout.nodes[i].pos;
}
} // namespace RegionDeformation
