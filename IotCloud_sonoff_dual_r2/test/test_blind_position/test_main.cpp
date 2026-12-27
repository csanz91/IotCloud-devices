// Host tests for the blind position estimate: pio test -e native

#include <unity.h>

#include "blind_position.h"

namespace
{
constexpr uint32_t FULL_OPEN = 16667;
constexpr uint32_t FULL_CLOSE = 18333;
constexpr uint32_t OPEN_COMMAND = 23500;

void open_for(BlindPosition &position, uint32_t ms) { position.moved(true, ms, FULL_OPEN, OPEN_COMMAND); }
void close_for(BlindPosition &position, uint32_t ms) { position.moved(false, ms, FULL_CLOSE, FULL_CLOSE); }
}

void setUp() {}
void tearDown() {}

void test_parse_accepts_numbers_in_range()
{
    const char *payloads[] = {"0", "40", "100", "12.5", "100.0"};
    const float expected[] = {0.0f, 40.0f, 100.0f, 12.5f, 100.0f};
    for (int i = 0; i < 5; i++)
    {
        float value = -1.0f;
        TEST_ASSERT_TRUE_MESSAGE(BlindPosition::parse(payloads[i], &value), payloads[i]);
        TEST_ASSERT_EQUAL_FLOAT(expected[i], value);
    }
}

void test_parse_rejects_malformed_and_out_of_range()
{
    const char *payloads[] = {"", "-1", "-0.1", "100.1", "101", "50%", "5 0", "abc", "nan", "inf", "0x10", "1e9", ".", "null"};
    for (const char *payload : payloads)
    {
        float value = 33.0f;
        TEST_ASSERT_FALSE_MESSAGE(BlindPosition::parse(payload, &value), payload);
        TEST_ASSERT_EQUAL_FLOAT(33.0f, value);
    }
}

void test_unknown_until_set_or_end_stop()
{
    BlindPosition position;
    open_for(position, FULL_OPEN / 2);
    TEST_ASSERT_FALSE(position.known());
    // From an unknown position only the full-open command time is conclusive.
    open_for(position, FULL_OPEN);
    TEST_ASSERT_FALSE(position.known());
    open_for(position, OPEN_COMMAND);
    TEST_ASSERT_TRUE(position.known());
    TEST_ASSERT_EQUAL_INT(100, position.rounded());

    BlindPosition closing;
    close_for(closing, FULL_CLOSE);
    TEST_ASSERT_TRUE(closing.known());
    TEST_ASSERT_EQUAL_INT(0, closing.rounded());
}

void test_moves_are_relative_to_the_synced_position()
{
    BlindPosition position;
    position.set(50.0f);
    open_for(position, FULL_OPEN / 4);
    TEST_ASSERT_EQUAL_INT(75, position.rounded());
    close_for(position, FULL_CLOSE / 2);
    TEST_ASSERT_EQUAL_INT(25, position.rounded());
}

void test_moves_stop_at_the_ends()
{
    BlindPosition position;
    position.set(90.0f);
    open_for(position, FULL_OPEN / 2);
    TEST_ASSERT_EQUAL_FLOAT(100.0f, position.percent());
    position.set(10.0f);
    close_for(position, FULL_CLOSE / 2);
    TEST_ASSERT_EQUAL_FLOAT(0.0f, position.percent());
}

int main(int, char **)
{
    UNITY_BEGIN();
    RUN_TEST(test_parse_accepts_numbers_in_range);
    RUN_TEST(test_parse_rejects_malformed_and_out_of_range);
    RUN_TEST(test_unknown_until_set_or_end_stop);
    RUN_TEST(test_moves_are_relative_to_the_synced_position);
    RUN_TEST(test_moves_stop_at_the_ends);
    return UNITY_END();
}
