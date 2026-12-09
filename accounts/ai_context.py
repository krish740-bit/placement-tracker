from collections import defaultdict

from django.db.models import Count, F, Q

from .models import Goal, Note, Question, Subject, Topic
from .services import get_user_goals_data


def _fmt_dt(dt):
    return dt.strftime("%Y-%m-%d") if dt else "Never"


def build_user_context(user):
    subjects = list(Subject.objects.filter(user=user).order_by("id"))
    annotated_topics = list(
        Topic.objects.filter(subject__user=user)
        .annotate(
            total_questions=Count("question"),
            solved_questions=Count("question", filter=Q(question__solved=True)),
            revision_questions=Count("question", filter=Q(question__needs_revision=True)),
        )
        .order_by("id")
    )

    topics_by_subject = defaultdict(list)
    total_questions = 0
    total_solved = 0
    total_revision = 0

    for topic in annotated_topics:
        topics_by_subject[topic.subject_id].append(topic)
        total_questions += topic.total_questions or 0
        total_solved += topic.solved_questions or 0
        total_revision += topic.revision_questions or 0

    context = [
        "=== OVERALL PROGRESS ===",
        f"Total questions: {total_questions}",
        f"Total solved: {total_solved}",
        f"Total marked for revision: {total_revision}",
        "\n=== SUBJECT / TOPIC PROGRESS ===",
    ]

    for subject in subjects:
        context.append(f"\nSubject: {subject.name}")
        for topic in topics_by_subject.get(subject.id, []):
            context.append(
                f"Topic: {topic.name} | "
                f"Total: {topic.total_questions} | "
                f"Solved: {topic.solved_questions} | "
                f"Revision: {topic.revision_questions}"
            )

    # -------------------------
    # REVISION QUEUE
    # -------------------------
    context.append("\n=== REVISION QUEUE ===")

    revision_questions = list(
        Question.objects.filter(topic__subject__user=user, needs_revision=True)
        .select_related("topic")
        .order_by(F("last_revised_at").asc(nulls_first=True), "id")
    )

    if revision_questions:
        for question in revision_questions:
            context.append(
                f"Question: {question.title} | "
                f"Topic: {question.topic.name} | "
                f"Difficulty: {question.difficulty} | "
                f"Solved: {question.solved} | "
                f"Last Revised: {_fmt_dt(question.last_revised_at)}"
            )
    else:
        context.append("No questions currently marked for revision.")

    # -------------------------
    # GOALS
    # -------------------------
    context.append("\n=== GOALS ===")

    goal_data = get_user_goals_data(user)

    if goal_data:
        for item in goal_data:
            goal = item["goal"]
            if goal.topic:
                scope = f"Topic: {goal.topic.name}"
            elif goal.subject:
                scope = f"Subject: {goal.subject.name}"
            else:
                scope = "All tracked subjects"

            completed = item["completed"]
            remaining = max(goal.target - completed, 0)

            context.append(
                f"Goal: {goal.title} | "
                f"Scope: {scope} | "
                f"Completed: {completed} | "
                f"Target: {goal.target} | "
                f"Remaining: {remaining}"
            )
    else:
        context.append("No goals created.")

    # -------------------------
    # NOTES
    # -------------------------
    context.append("\n=== NOTES ===")

    notes = list(Note.objects.filter(user=user))

    if notes:
        for note in notes:
            context.append(f"{note.title}: {note.content[:500]}")
    else:
        context.append("No notes available.")

    return "\n".join(context)


def build_page_context(user, page, object_id=None):

    if page == "dashboard":
        subjects = Subject.objects.filter(user=user)
        context = ["CURRENT PAGE: DASHBOARD"]
        for subject in subjects:
            context.append(f"Subject: {subject.name}")
        return "\n".join(context)

    if page == "subject" and object_id:
        try:
            subject_pk = int(object_id)
        except (TypeError, ValueError):
            return "CURRENT PAGE: Subject not found."

        subject = Subject.objects.filter(id=subject_pk, user=user).first()
        if not subject:
            return "CURRENT PAGE: Subject not found."

        context = ["CURRENT PAGE: SUBJECT", f"Subject: {subject.name}"]
        topics = Topic.objects.filter(subject=subject).annotate(
            total_questions=Count("question"),
            solved_questions=Count("question", filter=Q(question__solved=True)),
            revision_questions=Count("question", filter=Q(question__needs_revision=True)),
        )

        for topic in topics:
            context.append(
                f"Topic: {topic.name} | "
                f"Questions: {topic.total_questions} | "
                f"Solved: {topic.solved_questions} | "
                f"Revision: {topic.revision_questions}"
            )

        return "\n".join(context)

    if page == "topic" and object_id:
        try:
            topic_pk = int(object_id)
        except (TypeError, ValueError):
            return "CURRENT PAGE: Topic not found."

        topic = (
            Topic.objects.filter(id=topic_pk, subject__user=user)
            .select_related("subject")
            .first()
        )
        if not topic:
            return "CURRENT PAGE: Topic not found."

        context = [
            "CURRENT PAGE: TOPIC",
            f"Subject: {topic.subject.name}",
            f"Topic: {topic.name}",
        ]

        questions = Question.objects.filter(topic=topic).order_by("id")
        for question in questions:
            context.append(
                f"Question: {question.title} | "
                f"Difficulty: {question.difficulty} | "
                f"Solved: {question.solved} | "
                f"Solved At: {_fmt_dt(question.solved_at)} | "
                f"Revision: {question.needs_revision} | "
                f"Last Revised: {_fmt_dt(question.last_revised_at)}"
            )

        return "\n".join(context)

    if page == "revision":
        questions = (
            Question.objects.filter(topic__subject__user=user, needs_revision=True)
            .select_related("topic")
            .order_by(F("last_revised_at").asc(nulls_first=True), "id")
        )
        context = ["CURRENT PAGE: REVISION QUEUE"]
        for question in questions:
            context.append(
                f"Question: {question.title} | "
                f"Topic: {question.topic.name} | "
                f"Difficulty: {question.difficulty} | "
                f"Solved: {question.solved} | "
                f"Last Revised: {_fmt_dt(question.last_revised_at)}"
            )
        return "\n".join(context)

    if page == "goals":
        goal_data = get_user_goals_data(user)
        context = ["CURRENT PAGE: GOALS"]
        for item in goal_data:
            goal = item["goal"]
            if goal.topic:
                scope = f"Topic: {goal.topic.name}"
            elif goal.subject:
                scope = f"Subject: {goal.subject.name}"
            else:
                scope = "All tracked subjects"

            context.append(
                f"Goal: {goal.title} | "
                f"Scope: {scope} | "
                f"Completed: {item['completed']} | "
                f"Target: {goal.target}"
            )
        return "\n".join(context)

    return "CURRENT PAGE: General Placement Tracker page."
