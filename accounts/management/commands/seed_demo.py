from django.core.management.base import BaseCommand

from accounts.models import Goal, Note, Question, Subject, Topic
from accounts.services import ensure_demo_user_seeded


class Command(BaseCommand):
    help = "Idempotently create and populate the demo Placement Tracker user."

    def handle(self, *args, **options):
        user = ensure_demo_user_seeded()
        subjects_count = Subject.objects.filter(user=user).count()
        topics_count = Topic.objects.filter(subject__user=user).count()
        questions_count = Question.objects.filter(topic__subject__user=user).count()
        notes_count = Note.objects.filter(user=user).count()
        goals_count = Goal.objects.filter(user=user).count()

        self.stdout.write(
            self.style.SUCCESS(
                f"Demo user '{user.email}' ready: "
                f"{subjects_count} subjects, {topics_count} topics, "
                f"{questions_count} questions, {notes_count} notes, {goals_count} goals."
            )
        )
