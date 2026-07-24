from rag_agent.filters import build_search_filters


def test_admin_sees_everything_no_filter():
    assert build_search_filters(is_admin=True, visible_departments=[]) == {}


def test_non_admin_with_no_department_membership_sees_general_only():
    filters = build_search_filters(is_admin=False, visible_departments=[])
    assert filters == {
        "department": ["general"],
        "classification NOT": "restricted",
    }


def test_non_admin_department_member_sees_own_department_plus_general():
    filters = build_search_filters(is_admin=False, visible_departments=["finance"])
    assert filters["department"] == ["finance", "general"]
    assert filters["classification NOT"] == "restricted"


def test_department_list_is_deduplicated_and_sorted():
    filters = build_search_filters(
        is_admin=False, visible_departments=["hr", "general", "hr", "engineering"]
    )
    assert filters["department"] == ["engineering", "general", "hr"]


def test_restricted_is_the_only_classification_gated_regardless_of_department():
    # classification側の判定はdepartmentとは独立（プロジェクトAの
    # classification_department_visibleと同じ構造）。confidentialはdepartment条件だけで
    # 決まり、restrictedだけがis_adminでない限り常に除外される非対称ルールであることを固定する。
    filters = build_search_filters(is_admin=False, visible_departments=["hr"])
    assert filters["classification NOT"] == "restricted"
    assert "confidential" not in filters.values()
