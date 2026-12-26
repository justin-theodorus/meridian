#pragma once

#include <string>
#include <vector>

namespace meridian::benchmarks {

struct EnvironmentFact {
    std::string name;
    std::string value;
};

// The hardware, CPU governor and build flags a result depends on. What the system does not tell is
// reported as "unknown", never left out.
[[nodiscard]] std::vector<EnvironmentFact> run_environment();

}  // namespace meridian::benchmarks
