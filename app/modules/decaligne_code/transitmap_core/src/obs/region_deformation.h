#pragma once
#include "core/shape.h"
#include "obs/region.h"
#include <algorithm>
#include <cmath>
#include <limits>
#include <map>
#include <unordered_map>
#include <unordered_set>
#include <stdexcept>
namespace RegionDeformation {
    struct FaceInfo {
        std::vector<int> nodeLoop;
        std::vector<Point> polygon;
        Point centroid{ 0.0, 0.0 };
        double area = 0.0;
    };

    static double polygonAreaSigned(const std::vector<Point>& poly) {
        if (poly.size() < 3) return 0.0;
        double accum = 0.0;
        for (size_t i = 0, j = poly.size() - 1; i < poly.size(); j = i++) {
            accum += (poly[j].x * poly[i].y - poly[i].x * poly[j].y);
        }
        return 0.5 * accum;
    }

    static Point polygonCentroid(const std::vector<Point>& poly) {
        Point c{ 0.0, 0.0 };
        if (poly.empty()) return c;
        for (const auto& p : poly) {
            c.x += p.x;
            c.y += p.y;
        }
        c.x /= (double)poly.size();
        c.y /= (double)poly.size();
        return c;
    }

    static std::vector<FaceInfo> buildRouteFaces(const Shape& shape) {
        std::vector<FaceInfo> faces;
        const int n = (int)shape.nodes.size();
        if (n <= 2) return faces;

        std::vector<std::vector<int>> adj(n);
        std::unordered_set<long long> seenEdge;
        for (const auto& route : shape.routes) {
            if (route.isObstacle) continue;
            for (int segIndex : route.segmentIndices) {
                if (segIndex < 0 || segIndex >= (int)shape.segments.size()) continue;
                const auto& seg = shape.segments[segIndex];
                if (seg.a < 0 || seg.b < 0 || seg.a >= n || seg.b >= n || seg.a == seg.b) continue;
                const int lo = std::min(seg.a, seg.b);
                const int hi = std::max(seg.a, seg.b);
                const long long key = ((long long)lo << 32) | (unsigned int)hi;
                if (seenEdge.count(key)) continue;
                seenEdge.insert(key);
                adj[seg.a].push_back(seg.b);
                adj[seg.b].push_back(seg.a);
            }
        }

        std::vector<std::unordered_map<int, int>> nextCw(n);
        for (int i = 0; i < n; ++i) {
            auto& nb = adj[i];
            if (nb.empty()) continue;
            std::sort(nb.begin(), nb.end(), [&](int lhs, int rhs) {
                const Point& p = shape.nodes[i].pos;
                const Point& a = shape.nodes[lhs].pos;
                const Point& b = shape.nodes[rhs].pos;
                return std::atan2(a.y - p.y, a.x - p.x) < std::atan2(b.y - p.y, b.x - p.x);
                });
            for (int k = 0; k < (int)nb.size(); ++k) {
                const int prev = nb[(k - 1 + (int)nb.size()) % (int)nb.size()];
                const int curr = nb[k];
                nextCw[i][curr] = prev;
            }
        }

        std::unordered_set<long long> usedHalfEdges;
        auto halfEdgeKey = [](int u, int v) -> long long {
            return ((long long)u << 32) | (unsigned int)v;
            };

        for (int u = 0; u < n; ++u) {
            for (int v : adj[u]) {
                const long long startKey = halfEdgeKey(u, v);
                if (usedHalfEdges.count(startKey)) continue;
                if (!nextCw[v].count(u)) continue;

                std::vector<int> faceNodes;
                int a = u;
                int b = v;
                bool closed = false;
                for (int guard = 0; guard < n * 8; ++guard) {
                    const long long hk = halfEdgeKey(a, b);
                    if (usedHalfEdges.count(hk)) break;
                    usedHalfEdges.insert(hk);
                    faceNodes.push_back(a);

                    auto it = nextCw[b].find(a);
                    if (it == nextCw[b].end()) break;
                    const int c = it->second;
                    a = b;
                    b = c;
                    if (a == u && b == v) {
                        closed = true;
                        break;
                    }
                }
                if (!closed || faceNodes.size() < 3) continue;

                // A dead-end is traversed out and back in the same face. It
                // must not abort the half-edge walk or become a contour anchor.
                bool trimmed=true;
                while(trimmed && faceNodes.size()>2) {
                    trimmed=false;
                    for(size_t k=0;k<faceNodes.size();++k) {
                        size_t next=(k+1)%faceNodes.size(),prev=(k+faceNodes.size()-1)%faceNodes.size();
                        if(faceNodes[prev]!=faceNodes[next])continue;
                        if(next==0){faceNodes.erase(faceNodes.begin()+k);faceNodes.erase(faceNodes.begin());}
                        else {faceNodes.erase(faceNodes.begin()+next);faceNodes.erase(faceNodes.begin()+k);}
                        trimmed=true;break;
                    }
                }
                FaceInfo face;
                face.nodeLoop = std::move(faceNodes);
                face.polygon.reserve(face.nodeLoop.size());
                for (int nodeIndex : face.nodeLoop) {
                    if (nodeIndex < 0 || nodeIndex >= n) continue;
                    face.polygon.push_back(shape.nodes[nodeIndex].pos);
                }
                if (face.polygon.size() < 3) continue;
                const double signedArea = polygonAreaSigned(face.polygon);
                face.area = std::abs(signedArea);
                if (face.area <= 1e-6) continue;
                if (signedArea < 0.0) continue; // skip exterior face

                face.centroid = polygonCentroid(face.polygon);
                faces.push_back(std::move(face));
            }
        }
        return faces;
    }

inline Point sub(Point a,Point b){return {a.x-b.x,a.y-b.y};}
inline double dot(Point a,Point b){return a.x*b.x+a.y*b.y;}
inline Point lerp(Point a,Point b,double t){return {a.x+(b.x-a.x)*t,a.y+(b.y-a.y)*t};}
inline double cross(Point a,Point b,Point c){return (b.x-a.x)*(c.y-a.y)-(b.y-a.y)*(c.x-a.x);}

// The desktop view boundary closes perimeter cells. Use virtual frame edges
// only for face discovery: they never enter Shape, rendering, or export.
inline std::vector<FaceInfo> cells(const Shape& shape) {
    Shape framed=shape;
    double x0=1e30,y0=1e30,x1=-1e30,y1=-1e30;
    for(auto n:shape.nodes){x0=std::min(x0,n.pos.x);x1=std::max(x1,n.pos.x);y0=std::min(y0,n.pos.y);y1=std::max(y1,n.pos.y);}
    if(x1-x0<1e-6){x0-=100;x1+=100;}if(y1-y0<1e-6){y0-=100;y1+=100;}
    for(Point p:std::vector<Point>{{x0,y0},{x1,y0},{x1,y1},{x0,y1}}) {
        bool exists=false;for(auto n:framed.nodes)if(std::hypot(n.pos.x-p.x,n.pos.y-p.y)<1e-6){exists=true;break;}
        if(!exists){ShapeNode n;n.pos=p;framed.nodes.push_back(n);}
    }
    ShapeRoute frame;frame.id="region-cell-frame";
    for(int side=0;side<4;++side) {
        std::vector<int> ns;
        for(int i=0;i<int(framed.nodes.size());++i){auto p=framed.nodes[i].pos;if(std::abs((side%2?p.x:p.y)-(side==0?y0:side==1?x1:side==2?y1:x0))<1e-6)ns.push_back(i);}
        std::sort(ns.begin(),ns.end(),[&](int a,int b){return side%2?framed.nodes[a].pos.y<framed.nodes[b].pos.y:framed.nodes[a].pos.x<framed.nodes[b].pos.x;});
        for(size_t i=1;i<ns.size();++i){frame.segmentIndices.push_back(framed.segments.size());framed.segments.push_back({ns[i-1],ns[i]});}
    }
    framed.routes.push_back(frame);return buildRouteFaces(framed);
}

inline Point center(const std::vector<Point>& poly) {
    double area=0;Point c{};
    for(size_t i=0;i<poly.size();++i){auto a=poly[i],b=poly[(i+1)%poly.size()];double k=a.x*b.y-b.x*a.y;area+=k;c.x+=(a.x+b.x)*k;c.y+=(a.y+b.y)*k;}
    if(std::abs(area)>1e-8){c.x/=3*area;c.y/=3*area;if(Geometry::pointInPolygon(c,poly))return c;}
    c=polygonCentroid(poly);if(Geometry::pointInPolygon(c,poly))return c;
    for(size_t i=0;i<poly.size();++i){auto p=lerp(poly[i],poly[(i+1)%poly.size()],0.5);p=lerp(p,c,0.01);if(Geometry::pointInPolygon(p,poly))return p;}
    return c;
}
inline double segmentDistance(Point p, Point a, Point b) {
    Point edge = sub(b, a);
    double length2 = dot(edge, edge);
    double t = length2 ? std::clamp(dot(sub(p, a), edge) / length2, 0.0, 1.0) : 0;
    Point q = lerp(a, b, t);
    return std::hypot(p.x - q.x, p.y - q.y);
}

inline double boundaryDistance(Point p, const std::vector<Point>& ring) {
    double best = std::numeric_limits<double>::infinity();
    for (size_t i = 0; i < ring.size(); ++i)
        best = std::min(best, segmentDistance(p, ring[i], ring[(i+1) % ring.size()]));
    return best;
}
// Pick a point in
// the region with room around it, so expansion also works when its centroid
// lies exactly on a station or track.
inline double networkDistance(Point p, const Shape& shape) {
    double best = std::numeric_limits<double>::infinity();
    for (const auto& node : shape.nodes)
        best = std::min(best, std::hypot(p.x - node.pos.x, p.y - node.pos.y));
    for (const auto& edge : shape.segments) {
        const Point a = shape.nodes[edge.a].pos, b = shape.nodes[edge.b].pos;
        best = std::min(best, segmentDistance(p, a, b));
    }
    return best;
}

inline Point expansionOrigin(const Shape& shape, const std::vector<Point>& ring) {
    Point lo = shape.nodes.front().pos, hi = lo;
    for (const auto& node : shape.nodes) {
        lo.x = std::min(lo.x, node.pos.x);
        lo.y = std::min(lo.y, node.pos.y);
        hi.x = std::max(hi.x, node.pos.x);
        hi.y = std::max(hi.y, node.pos.y);
    }
    auto withinNetwork = [&](Point p) {
        return (lo.x == hi.x || (lo.x <= p.x && p.x <= hi.x))
            && (lo.y == hi.y || (lo.y <= p.y && p.y <= hi.y));
    };
    Point origin = center(ring);
    double clearance = networkDistance(origin, shape);
    // Keep an interior pivot away from both the network and the region border.
    const Point middle = origin;
    for (size_t i = 0; i < ring.size(); ++i) {
        Point next = ring[(i + 1) % ring.size()];
        for (Point target : {ring[i], lerp(ring[i], next, 0.5), lerp(ring[i], next, 1.0 / 3)}) {
            Point p = lerp(middle, target, 0.5);
            if (!Geometry::pointInPolygon(p, ring)) continue;
            double gap = std::min(networkDistance(p, shape), boundaryDistance(p, ring));
            if (gap > 0 && (withinNetwork(p) == withinNetwork(origin) ? gap > clearance : withinNetwork(p))) {
                origin = p;
                clearance = gap;
            }
        }
    }
    return origin;
}

using Ring = std::vector<Point>;
using EdgeKey = std::pair<int, int>;
constexpr double regionClearance = 0.01; // canvas units, also covers CRS round-off

inline bool touches(Point p, const Ring& ring) {
    return Geometry::pointInPolygon(p, ring) || boundaryDistance(p, ring) <= regionClearance;
}

inline bool touches(Point a, Point b, const std::vector<Ring>& rings) {
    if (segmentIntersectsAnyRegionPolygonInterior(a, b, rings)) return true;
    for (const auto& ring : rings)
        for (Point vertex : ring)
            if (segmentDistance(vertex, a, b) <= regionClearance) return true;
    return false;
}

// Distances in the dual graph count shared edges, including a split boundary
// made of several segments. Cells that only meet at a station are not neighbors.
struct CellGraph {
    std::vector<FaceInfo> faces;
    std::map<EdgeKey, std::vector<int>> owners;
    std::vector<std::vector<int>> neighbors;
    std::vector<std::vector<int>> branches;

    explicit CellGraph(const Shape& shape)
        : faces(buildRouteFaces(shape)), neighbors(faces.size()), branches(shape.nodes.size()) {
        for (int i = 0; i < int(faces.size()); ++i) {
            const auto& loop = faces[i].nodeLoop;
            for (size_t j = 0; j < loop.size(); ++j) {
                auto& incident = owners[std::minmax(loop[j], loop[(j+1) % loop.size()])];
                if (!incident.empty() && incident.back() != i) {
                    neighbors[i].push_back(incident.front());
                    neighbors[incident.front()].push_back(i);
                }
                if (incident.empty() || incident.back() != i) incident.push_back(i);
            }
        }
        for (const auto& edge : shape.segments) {
            if (owners.count(std::minmax(edge.a, edge.b))) continue;
            branches[edge.a].push_back(edge.b);
            branches[edge.b].push_back(edge.a);
        }
    }
};

inline void spreadTwoRings(std::vector<int>& depth, const std::vector<std::vector<int>>& adjacent) {
    for (int layer = 0; layer < 2; ++layer)
        for (size_t i = 0; i < depth.size(); ++i)
            if (depth[i] == layer)
                for (int j : adjacent[i]) depth[j] = std::min(depth[j], layer + 1);
}

inline void expandRegion(Shape& shape, const Ring& ring, const std::vector<Ring>& protectedRings) {
    const std::vector<Ring> current{ring};
    constexpr int outside = 3;
    std::vector<int> depth(shape.nodes.size(), outside);
    for (size_t i = 0; i < shape.nodes.size(); ++i)
        if (touches(shape.nodes[i].pos, ring)) depth[i] = 0;
    for (const auto& edge : shape.segments)
        if (touches(shape.nodes[edge.a].pos, shape.nodes[edge.b].pos, current))
            depth[edge.a] = depth[edge.b] = 0;
    if (std::find(depth.begin(), depth.end(), 0) == depth.end()) return;

    const Point pivot = expansionOrigin(shape, ring);
    const CellGraph graph(shape);
    std::vector<int> cellDepth(graph.faces.size(), outside);
    int source = -1;
    for (int i = 0; i < int(graph.faces.size()); ++i) {
        const auto& face = graph.faces[i];
        if (Geometry::pointInPolygon(pivot, face.polygon) &&
            (source < 0 || face.area < graph.faces[source].area)) source = i;
    }
    if (source >= 0) cellDepth[source] = 0;
    // A large region can also hit boundaries beyond the pivot's cell.
    // Seed the side facing the pivot only on those additional boundaries.
    for (const auto& [edge, incident] : graph.owners) {
        if (depth[edge.first] || depth[edge.second]) continue;
        if (std::find(incident.begin(), incident.end(), source) != incident.end()) continue;
        if (!touches(shape.nodes[edge.first].pos, shape.nodes[edge.second].pos, current)) continue;
        auto distance = [&](int i) {
            Point d = sub(graph.faces[i].centroid, pivot);
            return dot(d, d);
        };
        int nearest = *std::min_element(incident.begin(), incident.end(),
            [&](int a, int b) { return distance(a) < distance(b); });
        cellDepth[nearest] = 0;
    }
    spreadTwoRings(cellDepth, graph.neighbors);
    for (size_t i = 0; i < graph.faces.size(); ++i)
        for (int node : graph.faces[i].nodeLoop)
            depth[node] = std::min(depth[node], cellDepth[i]);
    // Open networks and dangling branches have no closed cell of their own.
    spreadTwoRings(depth, graph.branches);

    Point reach{};
    for (size_t i = 0; i < depth.size(); ++i) {
        if (depth[i] != 0) continue;
        Point d = sub(shape.nodes[i].pos, pivot);
        reach.x = std::max(reach.x, std::abs(d.x));
        reach.y = std::max(reach.y, std::abs(d.y));
    }
    std::vector<Point> motion(shape.nodes.size());
    std::vector<int> moving, affected;
    for (size_t i = 0; i < depth.size(); ++i) {
        if (depth[i] == outside) continue;
        moving.push_back(i);
        Point d = sub(shape.nodes[i].pos, pivot);
        // Cap the lever arm at the source cell so large neighboring cells do
        // not amplify the motion. One shared vertex has one displacement.
        const double weight = std::pow(0.25, depth[i]);
        motion[i] = {weight * std::clamp(d.x, -reach.x, reach.x),
                     weight * std::clamp(d.y, -reach.y, reach.y)};
    }
    for (size_t i = 0; i < shape.segments.size(); ++i) {
        const auto& e = shape.segments[i];
        if (depth[e.a] != outside || depth[e.b] != outside) affected.push_back(i);
    }
    auto position = [&](int i, double w, double h) -> Point {
        Point p = shape.nodes[i].pos;
        return {p.x + (w-1)*motion[i].x, p.y + (h-1)*motion[i].y};
    };
    auto fits = [&](double w, double h) {
        for (int i : moving)
            for (const auto& obstacle : protectedRings)
                if (touches(position(i,w,h), obstacle)) return false;
        for (int i : affected) {
            const auto& e = shape.segments[i];
            if (touches(position(e.a,w,h), position(e.b,w,h), protectedRings)) return false;
        }
        return true;
    };

    double upper = 2;
    while (!fits(upper, upper)) {
        upper *= 2;
        if (upper > 1e8) throw std::invalid_argument("Region does not fit within its local cell neighborhood");
    }
    auto leastFeasible = [](double high, const auto& feasible) {
        if (feasible(1.0)) return 1.0;
        double low = 1;
        for (int i = 0; i < 32; ++i) {
            double mid = (low + high) / 2;
            if (feasible(mid)) high = mid;
            else low = mid;
        }
        return high;
    };
    double width = leastFeasible(upper, [&](double s) { return fits(s, s); });
    double height = width;
    auto cost = [&](double w, double h) {
        double angularError = 0;
        for (int i : affected) {
            const auto& edge = shape.segments[i];
            Point d = sub(shape.nodes[edge.b].pos, shape.nodes[edge.a].pos);
            Point scaled = sub(position(edge.b,w,h), position(edge.a,w,h));
            if (dot(d,d) > 0 && dot(d,scaled) <= 0) return std::numeric_limits<double>::infinity();
            double lengths = dot(d, d) * dot(scaled, scaled);
            if (lengths == 0) continue;
            double determinant = d.x * scaled.y - d.y * scaled.x;
            angularError += determinant * determinant / lengths;
        }
        // Penalize footprint growth and mean squared sine of the angle change.
        return std::log(w * h) + 8 * angularError / std::max<size_t>(1, affected.size());
    };
    auto optimizeAxis = [&](double& scale, const auto& feasible, const auto& objective) {
        const double high = scale, low = leastFeasible(high, feasible);
        double best = objective(high);
        for (int step = 0; step < 12; ++step) {
            double candidate = low + (high - low) * step / 12;
            double score = objective(candidate);
            if (score < best && feasible(candidate)) {
                best = score;
                scale = candidate;
            }
        }
    };
    optimizeAxis(width, [&](double w) { return fits(w, height); }, [&](double w) { return cost(w, height); });
    optimizeAxis(height, [&](double h) { return fits(width, h); }, [&](double h) { return cost(width, h); });
    if (!std::isfinite(cost(width,height)))
        throw std::invalid_argument("Region expansion would fold a neighboring segment");
    for (int i : moving) shape.nodes[i].pos = position(i, width, height);
}

inline void apply(Shape& shape, const Region& region) {
    std::vector<Ring> polygons, protectedRings;
    buildRegionPolygons(region, polygons);
    for (const auto& ring : polygons) {
        protectedRings.push_back(ring);
        expandRegion(shape, ring, protectedRings);
    }
}
} // namespace RegionDeformation
