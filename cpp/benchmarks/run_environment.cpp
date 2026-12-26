#include "run_environment.hpp"

#include <sys/utsname.h>
#include <unistd.h>

#include <cstddef>
#include <cstdint>
#include <fstream>
#include <string>

#ifdef __APPLE__
#include <sys/sysctl.h>

#include <array>
#include <cstdio>
#include <memory>
#endif

namespace meridian::benchmarks {
namespace {

const std::string kUnknown = "unknown";

std::string operating_system() {
    utsname system{};
    if (uname(&system) != 0) {
        return kUnknown;
    }
    return std::string(system.sysname) + " " + system.release + " " + system.machine;
}

std::string memory() {
    const auto pages = sysconf(_SC_PHYS_PAGES);
    const auto page_bytes = sysconf(_SC_PAGESIZE);
    if (pages <= 0 || page_bytes <= 0) {
        return kUnknown;
    }
    constexpr std::int64_t kMebibyte = 1024 * 1024;
    return std::to_string(std::int64_t{pages} * page_bytes / kMebibyte) + " MiB";
}

#ifdef __APPLE__

std::string cpu_model() {
    std::array<char, 256> model{};
    std::size_t size = model.size() - 1;
    if (sysctlbyname("machdep.cpu.brand_string", model.data(), &size, nullptr, 0) != 0) {
        return kUnknown;
    }
    return model.data();
}

std::string first_line_of(const char* command) {
    const std::unique_ptr<std::FILE, int (*)(std::FILE*)> output(popen(command, "r"), pclose);
    std::array<char, 256> line{};
    if (!output || std::fgets(line.data(), line.size(), output.get()) == nullptr) {
        return kUnknown;
    }
    std::string text = line.data();
    while (!text.empty() && text.back() == '\n') {
        text.pop_back();
    }
    return text;
}

// macOS has no selectable governor. Low power mode and running on battery are what slow the CPU.
std::string cpu_governor() {
    return "none on macOS; low power mode " +
           first_line_of("/usr/bin/pmset -g | /usr/bin/awk '/lowpowermode/ {print $2}'") + "; " +
           first_line_of("/usr/bin/pmset -g batt");
}

#else

std::string cpu_model() {
    std::ifstream cpu_info("/proc/cpuinfo");
    for (std::string line; std::getline(cpu_info, line);) {
        const auto value = line.find(": ");
        if (line.starts_with("model name") && value != std::string::npos) {
            return line.substr(value + 2);
        }
    }
    return kUnknown;
}

std::string cpu_governor() {
    std::ifstream file("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor");
    std::string governor;
    return std::getline(file, governor) ? governor : kUnknown;
}

#endif

}  // namespace

std::vector<EnvironmentFact> run_environment() {
    return {
        {"cpu_model", cpu_model()},
        {"memory", memory()},
        {"operating_system", operating_system()},
        {"cpu_governor", cpu_governor()},
        {"compiler", MERIDIAN_COMPILER},
        {"build_type", MERIDIAN_BUILD_TYPE},
        {"build_flags", MERIDIAN_BUILD_FLAGS},
    };
}

}  // namespace meridian::benchmarks
