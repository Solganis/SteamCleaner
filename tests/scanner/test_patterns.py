from assertpy import assert_that

from steamcleaner.models.junk import JunkCategory
from steamcleaner.scanner.patterns import COMMON_PATTERNS, JunkPattern


class TestJunkPattern:
    def test_pattern_is_frozen(self):
        pattern = COMMON_PATTERNS[0]
        assert_that(pattern).is_instance_of(JunkPattern)

    def test_cross_platform_pattern(self):
        pattern = COMMON_PATTERNS[0]
        assert_that(pattern.category).is_equal_to(JunkCategory.CROSS_PLATFORM)
        assert_that(pattern.dir_regex.search("lib/darwin-x86_64")).is_true()
        assert_that(pattern.dir_regex.search("lib/linux-x86_64")).is_true()
        assert_that(pattern.dir_regex.search("lib/windows")).is_false()

    def test_shader_cache_pattern(self):
        pattern = COMMON_PATTERNS[1]
        assert_that(pattern.category).is_equal_to(JunkCategory.SHADER_CACHE)
        assert_that(pattern.dir_regex.search("shadercache")).is_true()
        assert_that(pattern.dir_regex.search("shader_cache")).is_true()
        assert_that(pattern.file_extensions).is_length(0)

    def test_all_patterns_have_descriptions(self):
        for pattern in COMMON_PATTERNS:
            assert_that(pattern.description).is_true()
            assert_that(pattern.category).is_instance_of(JunkCategory)
