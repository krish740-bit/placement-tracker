from collections import defaultdict
from datetime import timedelta
import ipaddress
import json
import re
import uuid

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import Count, F, Prefetch, Q
from django.urls import reverse
from django.utils import timezone

from .models import Goal, Note, Question, Subject, Topic

DEMO_USER_EMAIL = "demo@placementtracker.local"
EPHEMERAL_DEMO_PATTERN = re.compile(
    r"^demo_[0-9a-f]+@placementtracker\.local$", re.IGNORECASE
)
VALID_DIFFICULTIES = {
    Question.DIFFICULTY_EASY,
    Question.DIFFICULTY_MEDIUM,
    Question.DIFFICULTY_HARD,
}


def normalize_difficulty(raw_difficulty, default=Question.DIFFICULTY_MEDIUM):
    """Validate and normalize difficulty to one of Easy, Medium, Hard.

    Returns `default` if `raw_difficulty` is None or blank, or None if invalid.
    """
    if raw_difficulty is None:
        return default
    if not isinstance(raw_difficulty, str):
        return None
    cleaned = raw_difficulty.strip()
    if not cleaned:
        return default
    candidate = cleaned.capitalize()
    if candidate in VALID_DIFFICULTIES:
        return candidate
    return None


def validate_question_url(raw_url):
    """Validate an optional HTTP/HTTPS URL string.

    Returns (cleaned_url, error_message). Blank URLs return ("", None).
    """
    if raw_url is None:
        return "", None
    if not isinstance(raw_url, str):
        return None, "Link must be a string."
    link = raw_url.strip()
    if not link:
        return "", None
    validator = URLValidator(schemes=["http", "https"])
    try:
        validator(link)
    except ValidationError:
        return None, "Invalid URL provided for question link."
    return link, None


def sanitize_csv_cell(value):
    """Guard against CSV formula injection on spreadsheet export."""
    if value is None:
        return ""
    text = str(value)
    if text and (
        text[0] in ("=", "+", "-", "@", "\t", "\r")
        or text.lstrip().startswith(("=", "+", "-", "@"))
    ):
        return "'" + text
    return text


def is_ephemeral_demo_user(user):
    """Return True if the user is a temporary isolated demo sandbox user."""
    if not user or not user.is_authenticated:
        return False
    username = (user.username or "").strip()
    email = (user.email or "").strip()
    return bool(
        EPHEMERAL_DEMO_PATTERN.match(username) or EPHEMERAL_DEMO_PATTERN.match(email)
    )


def is_demo_user(user):
    """Return True if the user is either the shared or an ephemeral demo account."""
    if not user or not user.is_authenticated:
        return False
    username = (user.username or "").strip().lower()
    email = (user.email or "").strip().lower()
    return (
        username == DEMO_USER_EMAIL
        or email == DEMO_USER_EMAIL
        or is_ephemeral_demo_user(user)
    )


def cleanup_stale_demo_users(max_age_hours=2):
    """Delete ephemeral demo users older than `max_age_hours`."""
    cutoff = timezone.now() - timedelta(hours=max_age_hours)
    stale_qs = User.objects.filter(
        username__startswith="demo_",
        username__endswith="@placementtracker.local",
        date_joined__lt=cutoff,
    )
    deleted_count, _ = stale_qs.delete()
    return deleted_count


def get_client_ip(request):
    """Extract client IP safely from X-Forwarded-For or REMOTE_ADDR."""
    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if x_forwarded_for:
        candidate = x_forwarded_for.split(",")[0].strip()
        if candidate:
            try:
                ipaddress.ip_address(candidate)
                return candidate
            except ValueError:
                pass
    remote_addr = (request.META.get("REMOTE_ADDR") or "").strip()
    if remote_addr:
        return remote_addr
    return "unknown"


def is_rate_limited(cache_key, limit, window_seconds):
    """Increment a fixed-window counter in Django's cache; return True if limit exceeded."""
    if limit <= 0:
        return True
    if cache.add(cache_key, 1, timeout=window_seconds):
        return False
    try:
        current = cache.incr(cache_key)
    except ValueError:
        cache.set(cache_key, 1, timeout=window_seconds)
        return False
    return current > limit


def get_user_goals_data(user):
    """Compute goal progress for all user goals without N+1 queries."""
    goals = list(Goal.objects.filter(user=user).select_related("subject", "topic"))
    if not goals:
        return []

    solved_rows = (
        Question.objects.filter(topic__subject__user=user, solved=True)
        .values("topic_id", "topic__subject_id")
        .annotate(count=Count("id"))
    )

    topic_solved_map = {}
    subject_solved_map = defaultdict(int)
    total_solved_all = 0

    for row in solved_rows:
        count = row["count"]
        topic_solved_map[row["topic_id"]] = count
        subject_solved_map[row["topic__subject_id"]] += count
        total_solved_all += count

    goal_data = []
    for goal in goals:
        if goal.topic_id:
            completed = topic_solved_map.get(goal.topic_id, 0)
        elif goal.subject_id:
            completed = subject_solved_map.get(goal.subject_id, 0)
        else:
            completed = total_solved_all

        if goal.target > 0:
            progress = min((completed / goal.target) * 100, 100)
        else:
            progress = 0

        goal_data.append(
            {
                "goal": goal,
                "completed": completed,
                "target": goal.target,
                "progress": progress,
            }
        )

    return goal_data


def get_dashboard_context(user):
    """Build subject progress, aggregate metrics, and chart analytics for dashboard."""
    subjects = list(Subject.objects.filter(user=user).order_by("id"))
    annotated_topics = list(
        Topic.objects.filter(subject__user=user)
        .annotate(
            total_questions=Count("question"),
            solved_questions=Count("question", filter=Q(question__solved=True)),
        )
        .order_by("id")
    )

    topics_by_subject = defaultdict(list)
    for topic in annotated_topics:
        topics_by_subject[topic.subject_id].append(topic)

    subject_data = []
    for subject in subjects:
        topics = topics_by_subject.get(subject.id, [])
        subject_total = 0
        subject_solved = 0

        for topic in topics:
            subject_total += topic.total_questions
            subject_solved += topic.solved_questions

        subject_progress = (
            round((subject_solved / subject_total) * 100) if subject_total > 0 else 0
        )

        subject_data.append(
            {
                "subject": subject,
                "progress": subject_progress,
                "topic_count": len(topics),
                "total_questions": subject_total,
                "solved_questions": subject_solved,
            }
        )

    week_ago = timezone.now() - timedelta(days=7)
    question_agg = Question.objects.filter(topic__subject__user=user).aggregate(
        total_questions=Count("id"),
        total_solved=Count("id", filter=Q(solved=True)),
        total_revision=Count("id", filter=Q(needs_revision=True)),
        solved_this_week=Count("id", filter=Q(solved=True, solved_at__gte=week_ago)),
        easy_total=Count("id", filter=Q(difficulty=Question.DIFFICULTY_EASY)),
        easy_solved=Count(
            "id", filter=Q(difficulty=Question.DIFFICULTY_EASY, solved=True)
        ),
        medium_total=Count("id", filter=Q(difficulty=Question.DIFFICULTY_MEDIUM)),
        medium_solved=Count(
            "id", filter=Q(difficulty=Question.DIFFICULTY_MEDIUM, solved=True)
        ),
        hard_total=Count("id", filter=Q(difficulty=Question.DIFFICULTY_HARD)),
        hard_solved=Count(
            "id", filter=Q(difficulty=Question.DIFFICULTY_HARD, solved=True)
        ),
    )

    total_questions = question_agg["total_questions"] or 0
    total_solved = question_agg["total_solved"] or 0
    total_revision = question_agg["total_revision"] or 0
    solved_this_week = question_agg["solved_this_week"] or 0

    overall_progress = (
        round((total_solved / total_questions) * 100, 1) if total_questions > 0 else 0
    )

    goal_data = get_user_goals_data(user)
    active_goals_count = sum(1 for item in goal_data if item["completed"] < item["target"])
    completed_goals_count = sum(
        1 for item in goal_data if item["completed"] >= item["target"]
    )

    chart_data = {
        "subject_labels": [item["subject"].name for item in subject_data],
        "subject_progress": [item["progress"] for item in subject_data],
        "difficulty_labels": ["Easy", "Medium", "Hard"],
        "difficulty_totals": [
            question_agg["easy_total"] or 0,
            question_agg["medium_total"] or 0,
            question_agg["hard_total"] or 0,
        ],
        "difficulty_solved": [
            question_agg["easy_solved"] or 0,
            question_agg["medium_solved"] or 0,
            question_agg["hard_solved"] or 0,
        ],
        "difficulty_breakdown": {
            "Easy": {
                "total": question_agg["easy_total"] or 0,
                "solved": question_agg["easy_solved"] or 0,
            },
            "Medium": {
                "total": question_agg["medium_total"] or 0,
                "solved": question_agg["medium_solved"] or 0,
            },
            "Hard": {
                "total": question_agg["hard_total"] or 0,
                "solved": question_agg["hard_solved"] or 0,
            },
        },
    }

    return {
        "subject_data": subject_data,
        "total_subjects": len(subject_data),
        "total_questions": total_questions,
        "total_solved": total_solved,
        "overall_progress": overall_progress,
        "total_revision": total_revision,
        "solved_this_week": solved_this_week,
        "active_goals_count": active_goals_count,
        "completed_goals_count": completed_goals_count,
        "chart_data": chart_data,
        "chart_data_json": json.dumps(chart_data),
    }


def get_ai_sidebar_data(user):
    """Build lightweight live sidebar workspace data for the full-screen AI coach."""
    subjects_qs = (
        Subject.objects.filter(user=user)
        .prefetch_related(
            Prefetch(
                "topic_set",
                queryset=Topic.objects.order_by("id").prefetch_related(
                    Prefetch(
                        "question_set",
                        queryset=Question.objects.only(
                            "id", "topic_id", "solved", "needs_revision"
                        ),
                    )
                ),
            )
        )
        .order_by("id")
    )

    subjects_payload = []
    total_questions = 0
    total_solved = 0
    revision_count = 0

    for subject in subjects_qs:
        subject_total = 0
        subject_solved = 0
        topics_payload = []

        for topic in subject.topic_set.all():
            questions = list(topic.question_set.all())
            topic_total = len(questions)
            topic_solved = 0
            for question in questions:
                if question.solved:
                    topic_solved += 1
                if question.needs_revision:
                    revision_count += 1

            subject_total += topic_total
            subject_solved += topic_solved

            topics_payload.append(
                {
                    "id": topic.id,
                    "name": topic.name,
                    "url": reverse("topic_detail", args=[topic.id]),
                    "solved": topic_solved,
                    "total": topic_total,
                }
            )

        total_questions += subject_total
        total_solved += subject_solved
        subject_pct = (
            round((subject_solved / subject_total) * 100) if subject_total > 0 else 0
        )

        subjects_payload.append(
            {
                "id": subject.id,
                "name": subject.name,
                "url": reverse("subject_detail", args=[subject.id]),
                "solved": subject_solved,
                "total": subject_total,
                "pct": subject_pct,
                "topics": topics_payload,
            }
        )

    overall_pct = (
        round((total_solved / total_questions) * 100) if total_questions > 0 else 0
    )

    goal_data = get_user_goals_data(user)
    active_goals_count = sum(
        1 for item in goal_data if item["completed"] < item["target"]
    )

    return {
        "pulse": {
            "overall_pct": overall_pct,
            "total_solved": total_solved,
            "total_questions": total_questions,
            "revision_count": revision_count,
            "active_goals_count": active_goals_count,
            "dashboard_url": reverse("dashboard"),
            "revision_url": reverse("revision"),
            "goals_url": reverse("goals"),
        },
        "subjects": subjects_payload,
    }


def get_subject_detail_context(user, subject):
    """Build subject detail context with single-query topic annotations."""
    topics = list(
        Topic.objects.filter(subject=subject)
        .annotate(
            total_questions=Count("question"),
            solved_questions=Count("question", filter=Q(question__solved=True)),
            revision_questions=Count("question", filter=Q(question__needs_revision=True)),
        )
        .order_by("id")
    )

    topic_data = []
    weak_topics = []
    total_questions = 0
    solved_questions = 0
    revision_questions = 0

    for topic in topics:
        t_total = topic.total_questions or 0
        t_solved = topic.solved_questions or 0
        t_rev = topic.revision_questions or 0

        total_questions += t_total
        solved_questions += t_solved
        revision_questions += t_rev

        progress = round((t_solved / t_total) * 100) if t_total > 0 else 0

        topic_data.append(
            {
                "topic": topic,
                "total_questions": t_total,
                "solved_questions": t_solved,
                "progress": progress,
            }
        )

        if progress < 50 and t_total > 0:
            weak_topics.append({"topic": topic, "progress": progress})

    subject_progress = (
        round((solved_questions / total_questions) * 100) if total_questions > 0 else 0
    )

    subject_goals = Goal.objects.filter(
        user=user, subject=subject, topic__isnull=True
    )
    subject_goal_data = []
    for goal in subject_goals:
        progress = min((solved_questions / goal.target) * 100, 100) if goal.target > 0 else 0
        subject_goal_data.append(
            {
                "goal": goal,
                "completed": solved_questions,
                "target": goal.target,
                "progress": progress,
            }
        )

    notes = Note.objects.filter(subject=subject, user=user).select_related("topic")

    return {
        "subject": subject,
        "subject_progress": subject_progress,
        "topic_data": topic_data,
        "notes": notes,
        "total_questions": total_questions,
        "solved_questions": solved_questions,
        "revision_questions": revision_questions,
        "weak_topics": weak_topics,
        "subject_goal_data": subject_goal_data,
    }


def get_topic_detail_context(user, topic, q="", status="all", difficulty="all"):
    """Build topic detail context with unfiltered metrics and optional question filters."""
    stats = Question.objects.filter(topic=topic).aggregate(
        total_questions=Count("id"),
        solved_questions=Count("id", filter=Q(solved=True)),
    )
    total_questions = stats["total_questions"] or 0
    solved_questions = stats["solved_questions"] or 0
    progress = (solved_questions / total_questions) * 100 if total_questions > 0 else 0

    topic_goals = list(Goal.objects.filter(user=user, topic=topic).select_related("topic"))
    topic_goal_data = []
    for goal in topic_goals:
        goal_progress = (
            min((solved_questions / goal.target) * 100, 100) if goal.target > 0 else 0
        )
        topic_goal_data.append(
            {
                "goal": goal,
                "completed": solved_questions,
                "target": goal.target,
                "progress": goal_progress,
            }
        )

    questions = Question.objects.filter(topic=topic).order_by("id")

    q_clean = (q or "").strip()
    if q_clean:
        questions = questions.filter(title__icontains=q_clean)

    status_clean = (status or "all").strip().lower()
    if status_clean == "solved":
        questions = questions.filter(solved=True)
    elif status_clean == "unsolved":
        questions = questions.filter(solved=False)
    elif status_clean == "revision":
        questions = questions.filter(needs_revision=True)
    else:
        status_clean = "all"

    difficulty_clean = (difficulty or "all").strip()
    if difficulty_clean.lower() != "all":
        normalized_diff = normalize_difficulty(difficulty_clean, default=None)
        if normalized_diff:
            questions = questions.filter(difficulty=normalized_diff)
            difficulty_clean = normalized_diff
        else:
            difficulty_clean = "all"
    else:
        difficulty_clean = "all"

    return {
        "topic": topic,
        "questions": questions,
        "total_questions": total_questions,
        "solved_questions": solved_questions,
        "progress": progress,
        "topic_goals": topic_goals,
        "topic_goal_data": topic_goal_data,
        "q": q_clean,
        "status_filter": status_clean,
        "difficulty_filter": difficulty_clean,
        "difficulty_choices": Question.DIFFICULTY_CHOICES,
    }


def get_smart_revision_queryset(user):
    """Return user's revision queue ordered with longest unrevised (NULLs first) at top."""
    return (
        Question.objects.filter(topic__subject__user=user, needs_revision=True)
        .select_related("topic", "topic__subject")
        .order_by(F("last_revised_at").asc(nulls_first=True), "id")
    )


def get_question_toggle_payload(question, user):
    """Build JSON response payload after toggling question solved or revision state."""
    stats = Question.objects.filter(topic_id=question.topic_id).aggregate(
        total_questions=Count("id"),
        solved_questions=Count("id", filter=Q(solved=True)),
    )
    total_q = stats["total_questions"] or 0
    solved_q = stats["solved_questions"] or 0
    progress = round((solved_q / total_q) * 100, 1) if total_q > 0 else 0

    revision_count = Question.objects.filter(
        topic__subject__user=user, needs_revision=True
    ).count()

    topic_goals = []
    for goal in Goal.objects.filter(user=user, topic_id=question.topic_id):
        g_prog = min((solved_q / goal.target) * 100, 100) if goal.target > 0 else 0
        topic_goals.append(
            {
                "id": goal.id,
                "completed": solved_q,
                "target": goal.target,
                "progress": round(g_prog, 1),
            }
        )

    return {
        "success": True,
        "question_id": question.id,
        "solved": question.solved,
        "needs_revision": question.needs_revision,
        "solved_at": question.solved_at.isoformat() if question.solved_at else None,
        "last_revised_at": (
            question.last_revised_at.isoformat() if question.last_revised_at else None
        ),
        "topic_id": question.topic_id,
        "topic_total_questions": total_q,
        "topic_solved_questions": solved_q,
        "topic_progress": progress,
        "revision_count": revision_count,
        "topic_goals": topic_goals,
    }


STARTER_PACK = {
    "DSA": {
        "Arrays & Hashing": [
            ("Two Sum", "https://leetcode.com/problems/two-sum/", "Easy"),
            ("Contains Duplicate", "https://leetcode.com/problems/contains-duplicate/", "Easy"),
            ("Group Anagrams", "https://leetcode.com/problems/group-anagrams/", "Medium"),
            ("Product of Array Except Self", "https://leetcode.com/problems/product-of-array-except-self/", "Medium"),
        ],
        "Trees & Graphs": [
            ("Invert Binary Tree", "https://leetcode.com/problems/invert-binary-tree/", "Easy"),
            ("Binary Tree Level Order Traversal", "https://leetcode.com/problems/binary-tree-level-order-traversal/", "Medium"),
            ("Number of Islands", "https://leetcode.com/problems/number-of-islands/", "Medium"),
            ("Word Ladder", "https://leetcode.com/problems/word-ladder/", "Hard"),
        ],
        "Dynamic Programming": [
            ("Climbing Stairs", "https://leetcode.com/problems/climbing-stairs/", "Easy"),
            ("House Robber", "https://leetcode.com/problems/house-robber/", "Medium"),
            ("Longest Increasing Subsequence", "https://leetcode.com/problems/longest-increasing-subsequence/", "Medium"),
            ("Edit Distance", "https://leetcode.com/problems/edit-distance/", "Hard"),
        ],
    },
    "Operating Systems": {
        "Process & Threads": [
            ("Process vs Thread Lifecycle", "", "Easy"),
            ("Deadlock Conditions and Prevention", "", "Medium"),
            ("CPU Scheduling Algorithms Comparison", "", "Medium"),
        ],
        "Memory Management": [
            ("Paging vs Segmentation", "", "Medium"),
            ("Virtual Memory and Page Replacement", "", "Hard"),
        ],
    },
    "DBMS": {
        "SQL & Indexing": [
            ("Second Highest Salary Query", "https://leetcode.com/problems/second-highest-salary/", "Medium"),
            ("B+ Tree vs Hash Indexing", "", "Medium"),
        ],
        "Transactions & Normalization": [
            ("ACID Properties and Isolation Levels", "", "Medium"),
            ("1NF to BCNF Normalization Examples", "", "Easy"),
        ],
    },
    "Computer Networks": {
        "Core Protocols": [
            ("TCP 3-Way Handshake and Flow Control", "", "Medium"),
            ("HTTP vs HTTPS and TLS Handshake", "", "Medium"),
            ("DNS Resolution Flow", "", "Easy"),
        ],
    },
}


@transaction.atomic
def import_starter_pack_for_user(user):
    """Idempotently import curated DSA and CS Core starter pack for user."""
    subjects_created = 0
    topics_created = 0
    questions_created = 0

    for subject_name, topics_dict in STARTER_PACK.items():
        subject = Subject.objects.filter(user=user, name__iexact=subject_name).first()
        if not subject:
            subject = Subject.objects.create(user=user, name=subject_name)
            subjects_created += 1

        for topic_name, questions_list in topics_dict.items():
            topic = Topic.objects.filter(subject=subject, name__iexact=topic_name).first()
            if not topic:
                topic = Topic.objects.create(subject=subject, name=topic_name)
                topics_created += 1

            for q_title, q_link, q_diff in questions_list:
                if not Question.objects.filter(topic=topic, title__iexact=q_title).exists():
                    Question.objects.create(
                        topic=topic,
                        title=q_title,
                        link=q_link,
                        difficulty=q_diff,
                    )
                    questions_created += 1

    return {
        "subjects_created": subjects_created,
        "topics_created": topics_created,
        "questions_created": questions_created,
    }


def _populate_demo_data(user):
    """Populate a user account with the curated 4-subject demo dataset."""
    now = timezone.now()

    demo_curriculum = {
        "DSA": {
            "Arrays & Hashing": [
                {
                    "title": "Two Sum",
                    "link": "https://leetcode.com/problems/two-sum/",
                    "difficulty": "Easy",
                    "solved": True,
                    "needs_revision": False,
                    "solved_at": now - timedelta(days=12),
                    "last_revised_at": None,
                },
                {
                    "title": "Contains Duplicate",
                    "link": "https://leetcode.com/problems/contains-duplicate/",
                    "difficulty": "Easy",
                    "solved": True,
                    "needs_revision": False,
                    "solved_at": now - timedelta(days=9),
                    "last_revised_at": None,
                },
                {
                    "title": "Top K Frequent Elements",
                    "link": "https://leetcode.com/problems/top-k-frequent-elements/",
                    "difficulty": "Medium",
                    "solved": True,
                    "needs_revision": True,
                    "solved_at": now - timedelta(days=3),
                    "last_revised_at": now - timedelta(days=2),
                },
                {
                    "title": "Subarray Sum Equals K",
                    "link": "https://leetcode.com/problems/subarray-sum-equals-k/",
                    "difficulty": "Medium",
                    "solved": False,
                    "needs_revision": True,
                    "solved_at": None,
                    "last_revised_at": None,
                },
            ],
            "Trees & Graphs": [
                {
                    "title": "Invert Binary Tree",
                    "link": "https://leetcode.com/problems/invert-binary-tree/",
                    "difficulty": "Easy",
                    "solved": True,
                    "needs_revision": False,
                    "solved_at": now - timedelta(days=2),
                    "last_revised_at": None,
                },
                {
                    "title": "Course Schedule",
                    "link": "https://leetcode.com/problems/course-schedule/",
                    "difficulty": "Medium",
                    "solved": True,
                    "needs_revision": True,
                    "solved_at": now - timedelta(days=1),
                    "last_revised_at": now - timedelta(days=5),
                },
                {
                    "title": "Alien Dictionary",
                    "link": "https://leetcode.com/problems/alien-dictionary/",
                    "difficulty": "Hard",
                    "solved": False,
                    "needs_revision": True,
                    "solved_at": None,
                    "last_revised_at": None,
                },
            ],
            "Dynamic Programming": [
                {
                    "title": "Climbing Stairs",
                    "link": "https://leetcode.com/problems/climbing-stairs/",
                    "difficulty": "Easy",
                    "solved": True,
                    "needs_revision": False,
                    "solved_at": now - timedelta(days=4),
                    "last_revised_at": None,
                },
                {
                    "title": "Coin Change",
                    "link": "https://leetcode.com/problems/coin-change/",
                    "difficulty": "Medium",
                    "solved": False,
                    "needs_revision": True,
                    "solved_at": None,
                    "last_revised_at": now - timedelta(days=4),
                },
                {
                    "title": "Edit Distance",
                    "link": "https://leetcode.com/problems/edit-distance/",
                    "difficulty": "Hard",
                    "solved": False,
                    "needs_revision": False,
                    "solved_at": None,
                    "last_revised_at": None,
                },
            ],
        },
        "Operating Systems": {
            "Process & Synchronization": [
                {
                    "title": "Process States and Context Switching",
                    "link": "",
                    "difficulty": "Easy",
                    "solved": True,
                    "needs_revision": False,
                    "solved_at": now - timedelta(days=6),
                    "last_revised_at": None,
                },
                {
                    "title": "Mutex vs Semaphore & Producer-Consumer",
                    "link": "",
                    "difficulty": "Medium",
                    "solved": True,
                    "needs_revision": True,
                    "solved_at": now - timedelta(days=1),
                    "last_revised_at": now - timedelta(days=1),
                },
            ],
            "Virtual Memory": [
                {
                    "title": "Demand Paging & Thrashing",
                    "link": "",
                    "difficulty": "Hard",
                    "solved": False,
                    "needs_revision": False,
                    "solved_at": None,
                    "last_revised_at": None,
                },
            ],
        },
        "DBMS": {
            "SQL & Indexing": [
                {
                    "title": "Nth Highest Salary",
                    "link": "https://leetcode.com/problems/nth-highest-salary/",
                    "difficulty": "Medium",
                    "solved": True,
                    "needs_revision": False,
                    "solved_at": now - timedelta(days=2),
                    "last_revised_at": None,
                },
                {
                    "title": "Clustered vs Non-Clustered Index",
                    "link": "",
                    "difficulty": "Medium",
                    "solved": False,
                    "needs_revision": True,
                    "solved_at": None,
                    "last_revised_at": None,
                },
            ],
            "Transactions & Concurrency": [
                {
                    "title": "Two-Phase Locking & Serializability",
                    "link": "",
                    "difficulty": "Hard",
                    "solved": False,
                    "needs_revision": False,
                    "solved_at": None,
                    "last_revised_at": None,
                },
            ],
        },
        "Computer Networks": {
            "Transport & Application Layer": [
                {
                    "title": "TCP Congestion Control (AIMD, Slow Start)",
                    "link": "",
                    "difficulty": "Medium",
                    "solved": True,
                    "needs_revision": False,
                    "solved_at": now - timedelta(days=5),
                    "last_revised_at": None,
                },
                {
                    "title": "HTTP/2 vs HTTP/3 & QUIC",
                    "link": "",
                    "difficulty": "Hard",
                    "solved": False,
                    "needs_revision": False,
                    "solved_at": None,
                    "last_revised_at": None,
                },
            ],
        },
    }

    subject_objs = {}
    topic_objs = {}

    for subject_name, topics_dict in demo_curriculum.items():
        subject, _ = Subject.objects.get_or_create(user=user, name=subject_name)
        subject_objs[subject_name] = subject

        for topic_name, q_list in topics_dict.items():
            topic, _ = Topic.objects.get_or_create(subject=subject, name=topic_name)
            topic_objs[(subject_name, topic_name)] = topic

            for item in q_list:
                Question.objects.get_or_create(
                    topic=topic,
                    title=item["title"],
                    defaults={
                        "link": item["link"],
                        "difficulty": item["difficulty"],
                        "solved": item["solved"],
                        "needs_revision": item["needs_revision"],
                        "solved_at": item["solved_at"],
                        "last_revised_at": item["last_revised_at"],
                    },
                )

    Note.objects.get_or_create(
        user=user,
        subject=subject_objs["DSA"],
        title="Sliding Window & Prefix Sum Patterns",
        defaults={
            "topic": topic_objs[("DSA", "Arrays & Hashing")],
            "content": (
                "Use a hash map storing prefix_sum -> frequency for Subarray Sum Equals K. "
                "For variable sliding windows, expand right and shrink left while invariant breaks."
            ),
        },
    )
    Note.objects.get_or_create(
        user=user,
        subject=subject_objs["Operating Systems"],
        title="Deadlock Coffman Conditions",
        defaults={
            "topic": topic_objs[("Operating Systems", "Process & Synchronization")],
            "content": "Mutual Exclusion, Hold and Wait, No Preemption, Circular Wait.",
        },
    )
    Note.objects.get_or_create(
        user=user,
        subject=subject_objs["DBMS"],
        title="ACID Summary",
        defaults={
            "topic": topic_objs[("DBMS", "Transactions & Concurrency")],
            "content": "Atomicity, Consistency, Isolation, Durability. Redo/Undo logs enforce A & D.",
        },
    )

    Goal.objects.get_or_create(
        user=user,
        title="Solve 15 Core Placement Questions",
        defaults={"target": 15, "subject": None, "topic": None},
    )
    Goal.objects.get_or_create(
        user=user,
        title="Complete 8 DSA Questions",
        defaults={"target": 8, "subject": subject_objs["DSA"], "topic": None},
    )
    Goal.objects.get_or_create(
        user=user,
        title="Master Arrays & Hashing",
        defaults={
            "target": 3,
            "subject": subject_objs["DSA"],
            "topic": topic_objs[("DSA", "Arrays & Hashing")],
        },
    )

    return user


@transaction.atomic
def ensure_demo_user_seeded():
    """Idempotently create and populate the shared demo student account."""
    user, created = User.objects.get_or_create(
        username=DEMO_USER_EMAIL,
        defaults={
            "email": DEMO_USER_EMAIL,
            "first_name": "Demo Student",
        },
    )
    if created:
        user.set_unusable_password()
        user.save()

    return _populate_demo_data(user)


@transaction.atomic
def create_ephemeral_demo_user():
    """Clean up stale demo accounts and create a fresh isolated demo user."""
    cleanup_stale_demo_users(max_age_hours=2)
    demo_email = f"demo_{uuid.uuid4().hex[:8]}@placementtracker.local"
    user = User.objects.create(
        username=demo_email,
        email=demo_email,
        first_name="Demo Student",
    )
    user.set_unusable_password()
    user.save()
    return _populate_demo_data(user)
