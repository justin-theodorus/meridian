#include "meridian/core.hpp"

#include <gtest/gtest.h>

TEST(Core, AddsTwoIntegers) {
    EXPECT_EQ(meridian::add(2, 3), 5);
}
