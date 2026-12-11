#pragma once
#include "core/shape.h"
#include "obs/region.h"

namespace RegionDeformation {
struct FaceInfo {
    std::vector<int> nodeLoop;
    std::vector<Point> polygon;
    double area = 0.0;
};

double polygonAreaSigned(const std::vector<Point> &poly);
std::vector<FaceInfo> cells(const Shape &shape);
Point center(const std::vector<Point> &poly);
double boundaryDistance(Point p, const std::vector<Point> &ring);
Point sub(Point a, Point b);
double dot(Point a, Point b);
double cross(Point a, Point b, Point c);
void apply(Shape &shape, const Region &region);
// Preview and original share node and segment indices.
void apply(Shape &preview, const Shape &original, const Region &region);
} // namespace RegionDeformation
