"""Shared eligibility thresholds and supported languages."""

DEFAULT_THRESHOLDS = {
    "age_months": 24, "commit_count": 500,
    "qualifying_human_committers": 5, "commits_per_committer": 5,
    "merged_pr_count": 100, "reviewed_merged_pr_count": 30,
    "human_reviewer_count": 3,
}

EXTENSIONS = {
    "Python": {".py"}, "Java": {".java"},
    "C/C++": {".c", ".h", ".cpp", ".hpp", ".cc", ".cxx", ".hxx"},
    "JavaScript": {".js", ".jsx", ".ts", ".tsx"}, "Ruby": {".rb"},
    "Go": {".go"}, "PHP": {".php"},
}

SUPPORTED = {"Python", "Java", "C/C++"}
