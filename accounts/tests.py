import csv
import io
import json
import os
from datetime import timedelta
from unittest.mock import MagicMock, patch
from django.contrib.auth import get_user
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.core.management import call_command
from django.template.loader import get_template
from django.test import TestCase, Client, RequestFactory
from django.utils import timezone
from accounts.ai_service import (
    AIServiceError,
    QUOTA_MESSAGE,
    UNAVAILABLE_MESSAGE,
    _clean_env,
    ask_gemini,
)
from accounts.models import Subject, Topic, Question, Goal, Note
from accounts.services import (
    DEMO_USER_EMAIL,
    cleanup_stale_demo_users,
    create_ephemeral_demo_user,
    ensure_demo_user_seeded,
    get_dashboard_context,
    get_subject_detail_context,
    is_demo_user,
    is_ephemeral_demo_user,
    sanitize_csv_cell,
)
from accounts.views import csrf_failure
from placement_tracker.settings import _get_network_config


class AIAddQuestionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
        )
        self.other_user = User.objects.create_user(
            username="other@example.com",
            email="other@example.com",
            password="StrongPassword123!",
        )

        self.subject_dsa = Subject.objects.create(
            user=self.user, name="Data Structures"
        )
        self.subject_web = Subject.objects.create(
            user=self.user, name="Web Development"
        )

        self.topic_arrays = Topic.objects.create(
            subject=self.subject_dsa, name="Arrays"
        )
        self.topic_trees = Topic.objects.create(
            subject=self.subject_dsa, name="Trees"
        )

        # Other user's topic
        self.other_subject = Subject.objects.create(
            user=self.other_user, name="Other Subject"
        )
        self.other_topic = Topic.objects.create(
            subject=self.other_subject, name="Other Topic"
        )

        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def test_unauthenticated_request_rejected(self):
        anonymous_client = Client()
        response = anonymous_client.post(
            "/ai/add-question/",
            data=json.dumps({"topic": "Arrays", "title": "Two Sum"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response.url)

    def test_rejected_non_post_requests(self):
        response = self.client.get("/ai/add-question/")
        self.assertEqual(response.status_code, 405)
        data = response.json()
        self.assertIn("error", data)

    def test_invalid_json_payload(self):
        response = self.client.post(
            "/ai/add-question/",
            data="not-a-valid-json{",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Invalid JSON", response.json()["error"])

    def test_non_dict_json_payload(self):
        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps(["Arrays", "Two Sum"]),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("JSON object", response.json()["error"])

    def test_missing_title_rejected(self):
        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps({"topic": "Arrays", "title": "   "}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Question title cannot be empty", response.json()["error"])

    def test_title_length_limit(self):
        too_long_title = "A" * 201
        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps({"topic": "Arrays", "title": too_long_title}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("200 characters", response.json()["error"])

    def test_missing_topic_and_topic_id_rejected(self):
        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps({"title": "Two Sum"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Topic or topic ID is required", response.json()["error"])

    def test_topic_name_length_limit(self):
        too_long_topic = "T" * 101
        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps({"topic": too_long_topic, "title": "Valid Title"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("100 characters", response.json()["error"])

    def test_invalid_field_types(self):
        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps({"topic": 12345, "title": "Valid Title"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

        response2 = self.client.post(
            "/ai/add-question/",
            data=json.dumps({"topic": "Arrays", "title": ["Not a string"]}),
            content_type="application/json",
        )
        self.assertEqual(response2.status_code, 400)

    def test_invalid_url_rejected(self):
        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps(
                {
                    "topic": "Arrays",
                    "title": "Two Sum",
                    "link": "javascript:alert('xss')",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Invalid URL", response.json()["error"])

    def test_blank_url_allowed(self):
        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps(
                {
                    "topic": "Arrays",
                    "title": "Two Sum No Link",
                    "link": "",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        q = Question.objects.get(id=data["question_id"])
        self.assertEqual(q.link, "")
        self.assertEqual(q.title, "Two Sum No Link")

    def test_valid_url_allowed(self):
        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps(
                {
                    "topic": "Arrays",
                    "title": "Two Sum With Link",
                    "link": "https://leetcode.com/problems/two-sum/",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        q = Question.objects.get(id=data["question_id"])
        self.assertEqual(q.link, "https://leetcode.com/problems/two-sum/")

    def test_topic_not_found(self):
        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps({"topic": "Nonexistent Topic", "title": "Sample Q"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)
        self.assertIn("was not found", response.json()["error"])

    def test_unauthorized_topic_id(self):
        # Attempting to add a question using another user's topic ID
        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps(
                {
                    "topic_id": self.other_topic.id,
                    "title": "Unauthorized Add",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            Question.objects.filter(title="Unauthorized Add").exists()
        )

    def test_ambiguous_topic_rejected(self):
        # Create an identically named topic under another subject for the same user
        Topic.objects.create(subject=self.subject_web, name="Arrays")

        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps({"topic": "Arrays", "title": "Ambiguous Array Question"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Multiple topics named 'Arrays'", response.json()["error"])
        self.assertIn("Data Structures", response.json()["error"])
        self.assertIn("Web Development", response.json()["error"])

    def test_ambiguous_topic_disambiguated_by_subject(self):
        # Create an identically named topic under another subject for the same user
        Topic.objects.create(subject=self.subject_web, name="Arrays")

        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps(
                {
                    "topic": "Arrays",
                    "subject": "Web Development",
                    "title": "JS Array Methods",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        q = Question.objects.get(id=data["question_id"])
        self.assertEqual(q.topic.subject.name, "Web Development")

    def test_successful_question_creation_by_name(self):
        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps(
                {
                    "topic": "Trees",
                    "title": "Invert Binary Tree",
                    "link": "https://leetcode.com/problems/invert-binary-tree/",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertIn("Invert Binary Tree", data["message"])
        self.assertEqual(data["topic_name"], "Trees")

        q = Question.objects.get(id=data["question_id"])
        self.assertEqual(q.topic, self.topic_trees)
        self.assertFalse(q.solved)
        self.assertFalse(q.needs_revision)

    def test_successful_question_creation_by_id(self):
        response = self.client.post(
            "/ai/add-question/",
            data=json.dumps(
                {
                    "topic_id": self.topic_arrays.id,
                    "title": "Subarray Sum Equals K",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        q = Question.objects.get(id=data["question_id"])
        self.assertEqual(q.topic, self.topic_arrays)


class AIChatTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
        )
        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def test_unauthenticated_chat_rejected(self):
        anonymous = Client()
        response = anonymous.post(
            "/ai/chat/",
            data=json.dumps({"message": "Hello"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response.url)

    def test_non_post_chat_rejected(self):
        response = self.client.get("/ai/chat/")
        self.assertEqual(response.status_code, 405)

    def test_invalid_json_chat_rejected(self):
        response = self.client.post(
            "/ai/chat/",
            data="not-valid-json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_empty_message_chat_rejected(self):
        response = self.client.post(
            "/ai/chat/",
            data=json.dumps({"message": "   "}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Message cannot be empty", response.json()["error"])

    @patch("accounts.views.ask_gemini")
    def test_successful_chat_mocked(self, mock_ask):
        mock_ask.return_value = "Keep working on your Tree traversals!"
        response = self.client.post(
            "/ai/chat/",
            data=json.dumps({"message": "What should I practice?"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["reply"], "Keep working on your Tree traversals!"
        )


class LogoutTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
        )
        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def test_logout_get_rejected(self):
        # GET request to logout must be rejected with 405 Method Not Allowed
        response = self.client.get("/logout/")
        self.assertEqual(response.status_code, 405)

    def test_logout_post_successful(self):
        response = self.client.post("/logout/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response.url)


class SubjectTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
        )
        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def test_add_subject_unauthenticated_redirects_to_login(self):
        anonymous = Client()
        response = anonymous.post("/dashboard/add-subject/", data={"name": "Algorithms"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login/", response.url)

    def test_add_subject_post_creates_subject_and_redirects(self):
        response = self.client.post("/dashboard/add-subject/", data={"name": "Algorithms"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/dashboard/")
        self.assertTrue(Subject.objects.filter(user=self.user, name="Algorithms").exists())

    def test_add_subject_get_redirects_to_dashboard(self):
        response = self.client.get("/dashboard/add-subject/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/dashboard/")

    def test_add_subject_unsupported_method_returns_405(self):
        response = self.client.put("/dashboard/add-subject/", data={"name": "Algorithms"})
        self.assertEqual(response.status_code, 405)


class RevisionToggleNavigationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
        )
        self.other_user = User.objects.create_user(
            username="other@example.com",
            email="other@example.com",
            password="StrongPassword123!",
        )
        self.subject = Subject.objects.create(user=self.user, name="Data Structures")
        self.topic = Topic.objects.create(subject=self.subject, name="Graphs")
        self.question = Question.objects.create(
            topic=self.topic, title="Dijkstra Algorithm", needs_revision=True
        )

        self.other_subject = Subject.objects.create(user=self.other_user, name="Other")
        self.other_topic = Topic.objects.create(subject=self.other_subject, name="Other Topic")
        self.other_question = Question.objects.create(
            topic=self.other_topic, title="Other Question", needs_revision=True
        )

        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def test_toggle_revision_from_revision_page_redirects_to_revision(self):
        response = self.client.post(
            f"/questions/{self.question.id}/toggle-revision/",
            data={"next": "/revision/"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/revision/")
        self.question.refresh_from_db()
        self.assertFalse(self.question.needs_revision)

    def test_toggle_revision_from_topic_detail_redirects_to_topic_detail(self):
        topic_url = f"/topics/{self.topic.id}/"
        response = self.client.post(
            f"/questions/{self.question.id}/toggle-revision/",
            data={"next": topic_url},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, topic_url)
        self.question.refresh_from_db()
        self.assertFalse(self.question.needs_revision)

    def test_toggle_revision_fallback_without_next(self):
        response = self.client.post(
            f"/questions/{self.question.id}/toggle-revision/"
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, f"/topics/{self.topic.id}/")
        self.question.refresh_from_db()
        self.assertFalse(self.question.needs_revision)

    def test_toggle_revision_open_redirect_rejected(self):
        response = self.client.post(
            f"/questions/{self.question.id}/toggle-revision/",
            data={"next": "https://attacker.com/malicious"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, f"/topics/{self.topic.id}/")

    def test_toggle_revision_referer_used_when_no_next(self):
        response = self.client.post(
            f"/questions/{self.question.id}/toggle-revision/",
            HTTP_REFERER="http://testserver/revision/",
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "http://testserver/revision/")

    def test_toggle_revision_get_does_not_mutate(self):
        response = self.client.get(
            f"/questions/{self.question.id}/toggle-revision/",
            data={"next": "/revision/"},
        )
        self.assertEqual(response.status_code, 302)
        self.question.refresh_from_db()
        self.assertTrue(self.question.needs_revision)

    def test_toggle_revision_unauthorized_question_404(self):
        response = self.client.post(
            f"/questions/{self.other_question.id}/toggle-revision/",
            data={"next": "/revision/"},
        )
        self.assertEqual(response.status_code, 404)


class EditGoalTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
        )
        self.other_user = User.objects.create_user(
            username="other@example.com",
            email="other@example.com",
            password="StrongPassword123!",
        )
        self.subject1 = Subject.objects.create(user=self.user, name="DSA")
        self.topic1 = Topic.objects.create(subject=self.subject1, name="Recursion")
        self.topic2 = Topic.objects.create(subject=self.subject1, name="Dynamic Programming")

        self.subject2 = Subject.objects.create(user=self.user, name="System Design")
        self.topic3 = Topic.objects.create(subject=self.subject2, name="Caching")

        self.other_subject = Subject.objects.create(user=self.other_user, name="Other Subject")
        self.other_topic = Topic.objects.create(subject=self.other_subject, name="Other Topic")

        self.goal = Goal.objects.create(
            user=self.user,
            title="Solve 10 Recursion Questions",
            target=10,
            subject=self.subject1,
            topic=self.topic1,
        )

        self.other_goal = Goal.objects.create(
            user=self.other_user,
            title="Other Goal",
            target=5,
        )

        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def test_edit_goal_get_renders_preselected_values(self):
        response = self.client.get(f"/goals/edit/{self.goal.id}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="Solve 10 Recursion Questions"')
        self.assertContains(response, f'value="{self.subject1.id}"')
        self.assertContains(response, f'value="{self.topic1.id}"')
        self.assertContains(response, "selected")

    def test_edit_goal_change_subject_and_topic(self):
        response = self.client.post(
            f"/goals/edit/{self.goal.id}/",
            data={
                "title": "Master Caching",
                "target": "15",
                "subject": str(self.subject2.id),
                "topic": str(self.topic3.id),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/goals/")
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.title, "Master Caching")
        self.assertEqual(self.goal.target, 15)
        self.assertEqual(self.goal.subject, self.subject2)
        self.assertEqual(self.goal.topic, self.topic3)

    def test_edit_goal_clear_subject_and_topic(self):
        response = self.client.post(
            f"/goals/edit/{self.goal.id}/",
            data={
                "title": "General Prep Goal",
                "target": "20",
                "subject": "",
                "topic": "",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/goals/")
        self.goal.refresh_from_db()
        self.assertEqual(self.goal.title, "General Prep Goal")
        self.assertIsNone(self.goal.subject)
        self.assertIsNone(self.goal.topic)

    def test_edit_goal_topic_must_belong_to_subject(self):
        # topic3 belongs to subject2, but subject1 is submitted
        response = self.client.post(
            f"/goals/edit/{self.goal.id}/",
            data={
                "title": "Invalid Topic Subject Pair",
                "target": "5",
                "subject": str(self.subject1.id),
                "topic": str(self.topic3.id),
            },
        )
        self.assertEqual(response.status_code, 404)

    def test_edit_goal_unauthorized_subject_404(self):
        response = self.client.post(
            f"/goals/edit/{self.goal.id}/",
            data={
                "title": "Hacked Goal",
                "target": "5",
                "subject": str(self.other_subject.id),
                "topic": "",
            },
        )
        self.assertEqual(response.status_code, 404)

    def test_edit_goal_unauthorized_goal_404(self):
        response = self.client.get(f"/goals/edit/{self.other_goal.id}/")
        self.assertEqual(response.status_code, 404)

    def test_get_subject_topics_api(self):
        response = self.client.get(f"/subjects/{self.subject1.id}/topics/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("topics", data)
        topic_names = [t["name"] for t in data["topics"]]
        self.assertIn("Recursion", topic_names)
        self.assertIn("Dynamic Programming", topic_names)

    def test_get_subject_topics_unauthorized_404(self):
        response = self.client.get(f"/subjects/{self.other_subject.id}/topics/")
        self.assertEqual(response.status_code, 404)


class SubjectTopicQuestionCRUDTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
        )
        self.other_user = User.objects.create_user(
            username="other@example.com",
            email="other@example.com",
            password="StrongPassword123!",
        )
        self.subject = Subject.objects.create(user=self.user, name="DSA")
        self.topic = Topic.objects.create(subject=self.subject, name="Arrays")
        self.question = Question.objects.create(
            topic=self.topic,
            title="Two Sum",
            link="https://leetcode.com/problems/two-sum/",
            difficulty="Easy",
        )

        self.other_subject = Subject.objects.create(user=self.other_user, name="Other Sub")
        self.other_topic = Topic.objects.create(subject=self.other_subject, name="Other Top")
        self.other_question = Question.objects.create(
            topic=self.other_topic, title="Other Q"
        )

        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def test_edit_subject_success_and_validation(self):
        resp_get = self.client.get(f"/subjects/{self.subject.id}/edit/")
        self.assertEqual(resp_get.status_code, 200)

        resp_empty = self.client.post(
            f"/subjects/{self.subject.id}/edit/", data={"name": "   "}
        )
        self.assertEqual(resp_empty.status_code, 200)
        self.assertContains(resp_empty, "cannot be empty")

        resp_ok = self.client.post(
            f"/subjects/{self.subject.id}/edit/", data={"name": "  Algorithms  "}
        )
        self.assertEqual(resp_ok.status_code, 302)
        self.subject.refresh_from_db()
        self.assertEqual(self.subject.name, "Algorithms")

    def test_edit_and_delete_subject_ownership_and_post_only(self):
        self.assertEqual(
            self.client.get(f"/subjects/{self.other_subject.id}/edit/").status_code, 404
        )
        self.assertEqual(
            self.client.post(f"/subjects/{self.other_subject.id}/delete/").status_code, 404
        )
        self.assertEqual(
            self.client.get(f"/subjects/{self.subject.id}/delete/").status_code, 405
        )
        resp_del = self.client.post(f"/subjects/{self.subject.id}/delete/")
        self.assertEqual(resp_del.status_code, 302)
        self.assertEqual(resp_del.url, "/dashboard/")
        self.assertFalse(Subject.objects.filter(id=self.subject.id).exists())

    def test_edit_and_delete_topic_crud_and_isolation(self):
        resp_get = self.client.get(f"/topics/{self.topic.id}/edit/")
        self.assertEqual(resp_get.status_code, 200)

        resp_ok = self.client.post(
            f"/topics/{self.topic.id}/edit/", data={"name": "Arrays & Hashing"}
        )
        self.assertEqual(resp_ok.status_code, 302)
        self.assertEqual(resp_ok.url, f"/subjects/{self.subject.id}/")
        self.topic.refresh_from_db()
        self.assertEqual(self.topic.name, "Arrays & Hashing")

        self.assertEqual(
            self.client.get(f"/topics/{self.other_topic.id}/edit/").status_code, 404
        )
        self.assertEqual(
            self.client.post(f"/topics/{self.other_topic.id}/delete/").status_code, 404
        )
        self.assertEqual(
            self.client.get(f"/topics/{self.topic.id}/delete/").status_code, 405
        )
        resp_del = self.client.post(f"/topics/{self.topic.id}/delete/")
        self.assertEqual(resp_del.status_code, 302)
        self.assertEqual(resp_del.url, f"/subjects/{self.subject.id}/")
        self.assertFalse(Topic.objects.filter(id=self.topic.id).exists())

    def test_edit_question_updates_fields_and_timestamps(self):
        resp_get = self.client.get(f"/questions/{self.question.id}/edit/")
        self.assertEqual(resp_get.status_code, 200)

        # Invalid URL rejected
        resp_bad_url = self.client.post(
            f"/questions/{self.question.id}/edit/",
            data={
                "title": "Two Sum",
                "link": "javascript:alert(1)",
                "difficulty": "Hard",
            },
        )
        self.assertEqual(resp_bad_url.status_code, 200)
        self.assertContains(resp_bad_url, "Invalid URL")

        # Valid update marking solved=on
        resp_ok = self.client.post(
            f"/questions/{self.question.id}/edit/",
            data={
                "title": "Two Sum II",
                "link": "https://leetcode.com/problems/two-sum-ii-input-array-is-sorted/",
                "difficulty": "Hard",
                "solved": "on",
                "needs_revision": "on",
            },
        )
        self.assertEqual(resp_ok.status_code, 302)
        self.question.refresh_from_db()
        self.assertEqual(self.question.title, "Two Sum II")
        self.assertEqual(self.question.difficulty, "Hard")
        self.assertTrue(self.question.solved)
        self.assertTrue(self.question.needs_revision)
        self.assertIsNotNone(self.question.solved_at)

    def test_delete_question_and_ownership(self):
        self.assertEqual(
            self.client.get(f"/questions/{self.other_question.id}/edit/").status_code, 404
        )
        self.assertEqual(
            self.client.post(f"/questions/{self.other_question.id}/delete/").status_code, 404
        )
        self.assertEqual(
            self.client.get(f"/questions/{self.question.id}/delete/").status_code, 405
        )
        # Open redirect ignored
        resp_del = self.client.post(
            f"/questions/{self.question.id}/delete/",
            data={"next": "https://evil.example.com/"},
        )
        self.assertEqual(resp_del.status_code, 302)
        self.assertEqual(resp_del.url, f"/topics/{self.topic.id}/")
        self.assertFalse(Question.objects.filter(id=self.question.id).exists())

    def test_add_question_difficulty_and_url_validation(self):
        resp_bad_diff = self.client.post(
            f"/topics/{self.topic.id}/add-question/",
            data={"title": "Bad Diff", "difficulty": "Impossible"},
        )
        self.assertEqual(resp_bad_diff.status_code, 302)
        self.assertFalse(Question.objects.filter(title="Bad Diff").exists())

        resp_bad_url = self.client.post(
            f"/topics/{self.topic.id}/add-question/",
            data={"title": "Bad URL", "link": "ftp://bad.example.com", "difficulty": "Easy"},
        )
        self.assertEqual(resp_bad_url.status_code, 302)
        self.assertFalse(Question.objects.filter(title="Bad URL").exists())

        resp_ok = self.client.post(
            f"/topics/{self.topic.id}/add-question/",
            data={"title": "  3Sum  ", "link": "", "difficulty": "hard"},
        )
        self.assertEqual(resp_ok.status_code, 302)
        q = Question.objects.get(title="3Sum")
        self.assertEqual(q.difficulty, "Hard")


class ActivityTimestampsAjaxAndQueueTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
        )
        self.other_user = User.objects.create_user(
            username="other@example.com",
            email="other@example.com",
            password="StrongPassword123!",
        )
        self.subject = Subject.objects.create(user=self.user, name="DSA")
        self.topic = Topic.objects.create(subject=self.subject, name="Graphs")
        self.q1 = Question.objects.create(
            topic=self.topic, title="BFS", difficulty="Easy", needs_revision=True
        )
        self.q2 = Question.objects.create(
            topic=self.topic,
            title="DFS",
            difficulty="Medium",
            needs_revision=True,
            last_revised_at=timezone.now() - timedelta(days=5),
        )
        self.q3 = Question.objects.create(
            topic=self.topic,
            title="Dijkstra",
            difficulty="Hard",
            needs_revision=True,
            last_revised_at=timezone.now() - timedelta(days=1),
        )
        self.goal = Goal.objects.create(
            user=self.user, title="Solve Graphs", target=3, subject=self.subject, topic=self.topic
        )

        self.other_subject = Subject.objects.create(user=self.other_user, name="Other")
        self.other_topic = Topic.objects.create(subject=self.other_subject, name="Other T")
        self.other_q = Question.objects.create(topic=self.other_topic, title="Other Q")

        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def test_toggle_solved_updates_solved_at_and_ajax_payload(self):
        # Standard POST redirect preserved
        resp_std = self.client.post(f"/questions/{self.q1.id}/toggle-solved/")
        self.assertEqual(resp_std.status_code, 302)
        self.assertEqual(resp_std.url, f"/topics/{self.topic.id}/")
        self.q1.refresh_from_db()
        self.assertTrue(self.q1.solved)
        self.assertIsNotNone(self.q1.solved_at)

        # AJAX toggle back to unsolved clears solved_at
        resp_ajax = self.client.post(
            f"/questions/{self.q1.id}/toggle-solved/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_ajax.status_code, 200)
        data = resp_ajax.json()
        self.assertTrue(data["success"])
        self.assertFalse(data["solved"])
        self.assertIsNone(data["solved_at"])
        self.assertEqual(data["topic_total_questions"], 3)
        self.assertEqual(data["topic_solved_questions"], 0)
        self.assertEqual(data["topic_progress"], 0)
        self.assertEqual(data["revision_count"], 3)

        # AJAX Accept: application/json toggles back to solved
        resp_accept = self.client.post(
            f"/questions/{self.q1.id}/toggle-solved/",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(resp_accept.status_code, 200)
        data2 = resp_accept.json()
        self.assertTrue(data2["solved"])
        self.assertIsNotNone(data2["solved_at"])
        self.assertEqual(data2["topic_solved_questions"], 1)
        self.assertGreater(data2["topic_progress"], 0)
        self.assertEqual(len(data2["topic_goals"]), 1)

    def test_ajax_get_rejected_with_405(self):
        resp = self.client.get(
            f"/questions/{self.q1.id}/toggle-solved/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 405)

    def test_toggle_revision_ajax_and_mark_revised(self):
        # Mark q1 as revised (keeps needs_revision=True, sets last_revised_at)
        resp_mark = self.client.post(
            f"/questions/{self.q1.id}/mark-revised/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_mark.status_code, 200)
        self.q1.refresh_from_db()
        self.assertTrue(self.q1.needs_revision)
        self.assertIsNotNone(self.q1.last_revised_at)

        # Toggle revision off via AJAX updates last_revised_at and revision_count
        resp_rev = self.client.post(
            f"/questions/{self.q1.id}/toggle-revision/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_rev.status_code, 200)
        data = resp_rev.json()
        self.assertFalse(data["needs_revision"])
        self.assertIsNotNone(data["last_revised_at"])
        self.assertEqual(data["revision_count"], 2)

        # Unauthorized mark-revised returns 404
        resp_unauth = self.client.post(f"/questions/{self.other_q.id}/mark-revised/")
        self.assertEqual(resp_unauth.status_code, 404)

    def test_smart_revision_queue_ordering_nulls_first_then_oldest(self):
        resp = self.client.get("/revision/")
        self.assertEqual(resp.status_code, 200)
        ordered_ids = [q.id for q in resp.context["questions"]]
        # q1 has None, q2 is 5 days ago, q3 is 1 day ago
        self.assertEqual(ordered_ids, [self.q1.id, self.q2.id, self.q3.id])

    def test_topic_detail_search_status_and_difficulty_filters(self):
        self.q1.solved = True
        self.q1.save()
        self.q2.needs_revision = False
        self.q2.save()

        # Search by substring
        resp_q = self.client.get(f"/topics/{self.topic.id}/?q=dijk")
        self.assertEqual(resp_q.status_code, 200)
        self.assertEqual([q.id for q in resp_q.context["questions"]], [self.q3.id])
        # Unfiltered stats stay accurate
        self.assertEqual(resp_q.context["total_questions"], 3)
        self.assertEqual(resp_q.context["solved_questions"], 1)

        # Status filter
        resp_solved = self.client.get(f"/topics/{self.topic.id}/?status=solved")
        self.assertEqual([q.id for q in resp_solved.context["questions"]], [self.q1.id])

        resp_unsolved = self.client.get(f"/topics/{self.topic.id}/?status=unsolved")
        self.assertEqual(
            [q.id for q in resp_unsolved.context["questions"]], [self.q2.id, self.q3.id]
        )

        resp_rev = self.client.get(f"/topics/{self.topic.id}/?status=revision")
        self.assertEqual(
            [q.id for q in resp_rev.context["questions"]], [self.q1.id, self.q3.id]
        )

        # Difficulty filter
        resp_hard = self.client.get(f"/topics/{self.topic.id}/?difficulty=Hard")
        self.assertEqual([q.id for q in resp_hard.context["questions"]], [self.q3.id])


class DashboardServicesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
        )
        self.s1 = Subject.objects.create(user=self.user, name="DSA")
        self.t1 = Topic.objects.create(subject=self.s1, name="Arrays")
        now = timezone.now()
        Question.objects.create(
            topic=self.t1, title="Q1", difficulty="Easy", solved=True, solved_at=now
        )
        Question.objects.create(
            topic=self.t1,
            title="Q2",
            difficulty="Medium",
            solved=True,
            solved_at=now - timedelta(days=14),
            needs_revision=True,
        )
        Question.objects.create(
            topic=self.t1, title="Q3", difficulty="Hard", solved=False
        )
        Goal.objects.create(user=self.user, title="Active Goal", target=5)
        Goal.objects.create(user=self.user, title="Completed Goal", target=2)

        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def test_dashboard_metrics_and_chart_data(self):
        ctx = get_dashboard_context(self.user)
        self.assertEqual(ctx["total_subjects"], 1)
        self.assertEqual(ctx["total_questions"], 3)
        self.assertEqual(ctx["total_solved"], 2)
        self.assertEqual(ctx["total_revision"], 1)
        self.assertEqual(ctx["solved_this_week"], 1)
        self.assertEqual(ctx["active_goals_count"], 1)
        self.assertEqual(ctx["completed_goals_count"], 1)
        self.assertAlmostEqual(ctx["overall_progress"], 66.7)
        self.assertEqual(ctx["chart_data"]["subject_labels"], ["DSA"])
        self.assertEqual(
            ctx["chart_data"]["difficulty_breakdown"]["Easy"],
            {"total": 1, "solved": 1},
        )
        self.assertEqual(
            ctx["chart_data"]["difficulty_breakdown"]["Hard"],
            {"total": 1, "solved": 0},
        )

        resp = self.client.get("/dashboard/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="dashboard-chart-data"')


class ColdStartAndProductivityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
        )
        self.other_user = User.objects.create_user(
            username="other@example.com",
            email="other@example.com",
            password="StrongPassword123!",
        )
        self.subject = Subject.objects.create(user=self.user, name="DSA")
        self.topic = Topic.objects.create(subject=self.subject, name="Arrays")
        self.other_subject = Subject.objects.create(user=self.other_user, name="Secret")
        self.other_topic = Topic.objects.create(subject=self.other_subject, name="Secret Topic")
        Question.objects.create(topic=self.other_topic, title="Secret Question")

        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def test_seed_demo_command_is_idempotent(self):
        out = io.StringIO()
        call_command("seed_demo", stdout=out)
        demo_user = User.objects.get(username=DEMO_USER_EMAIL)
        first_counts = (
            Subject.objects.filter(user=demo_user).count(),
            Topic.objects.filter(subject__user=demo_user).count(),
            Question.objects.filter(topic__subject__user=demo_user).count(),
            Note.objects.filter(user=demo_user).count(),
            Goal.objects.filter(user=demo_user).count(),
        )

        call_command("seed_demo", stdout=out)
        second_counts = (
            Subject.objects.filter(user=demo_user).count(),
            Topic.objects.filter(subject__user=demo_user).count(),
            Question.objects.filter(topic__subject__user=demo_user).count(),
            Note.objects.filter(user=demo_user).count(),
            Goal.objects.filter(user=demo_user).count(),
        )
        self.assertEqual(first_counts, second_counts)
        self.assertGreater(first_counts[0], 0)
        self.assertGreater(first_counts[2], 0)

    def test_demo_login_post_only_and_logs_in(self):
        anon = Client()
        self.assertEqual(anon.get("/login/demo/").status_code, 405)

        resp = anon.post("/login/demo/")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, "/dashboard/")
        dash = anon.get("/dashboard/")
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, "Operating Systems")

    def test_bulk_import_questions_validation_and_counts(self):
        bulk_text = "\n".join(
            [
                "",
                "Two Sum | https://leetcode.com/problems/two-sum/ | Easy",
                "Valid Title Only",
                "Valid With Link | https://example.com/q",
                "Bad Link | javascript:alert(1) | Medium",
                "Bad Difficulty | https://example.com/q2 | Impossible",
                "   ",
                "Extra Pipe | https://example.com/q3 | Hard | Extra",
            ]
        )
        resp = self.client.post(
            f"/topics/{self.topic.id}/bulk-import/",
            data={"questions_text": bulk_text},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(Question.objects.filter(topic=self.topic).count(), 3)
        self.assertEqual(Question.objects.get(title="Two Sum").difficulty, "Easy")
        self.assertEqual(Question.objects.get(title="Valid Title Only").difficulty, "Medium")
        msgs = [m.message for m in get_messages(resp.wsgi_request)]
        self.assertTrue(any("Imported 3 question(s)" in m and "Skipped 3" in m for m in msgs))

    def test_starter_pack_import_is_idempotent(self):
        self.assertEqual(self.client.get("/dashboard/import-starter-pack/").status_code, 405)
        resp1 = self.client.post("/dashboard/import-starter-pack/")
        self.assertEqual(resp1.status_code, 302)
        q_count_1 = Question.objects.filter(topic__subject__user=self.user).count()
        self.assertGreater(q_count_1, 10)

        resp2 = self.client.post("/dashboard/import-starter-pack/")
        self.assertEqual(resp2.status_code, 302)
        q_count_2 = Question.objects.filter(topic__subject__user=self.user).count()
        self.assertEqual(q_count_1, q_count_2)

    def test_csv_export_columns_isolation_and_formula_safety(self):
        Question.objects.create(
            topic=self.topic,
            title="=CMD('calc')",
            link="https://example.com/q",
            difficulty="Hard",
            solved=True,
            solved_at=timezone.now(),
        )
        Question.objects.create(
            topic=self.topic,
            title="  +SUM(A1:A2)",
            difficulty="Easy",
        )
        resp = self.client.get("/export/csv/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp["Content-Type"])
        self.assertIn("placement_tracker_export.csv", resp["Content-Disposition"])

        rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8"))))
        self.assertEqual(
            rows[0],
            [
                "Subject",
                "Topic",
                "Question Title",
                "Difficulty",
                "Link",
                "Solved",
                "Needs Revision",
                "Solved At",
                "Last Revised At",
            ],
        )
        titles = [r[2] for r in rows[1:]]
        self.assertIn("'=CMD('calc')", titles)
        self.assertIn("'  +SUM(A1:A2)", titles)
        self.assertNotIn("Secret Question", titles)
        self.assertEqual(sanitize_csv_cell("@SUM(1,2)"), "'@SUM(1,2)")


class AIUpgradeAndValidationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
        )
        self.other_user = User.objects.create_user(
            username="other@example.com",
            email="other@example.com",
            password="StrongPassword123!",
        )
        self.subject = Subject.objects.create(user=self.user, name="DSA")
        self.topic1 = Topic.objects.create(subject=self.subject, name="Arrays")
        self.topic2 = Topic.objects.create(subject=self.subject, name="Hashing")
        self.q1 = Question.objects.create(
            topic=self.topic1, title="Two Sum", difficulty="Easy", needs_revision=False
        )
        self.q_dup1 = Question.objects.create(
            topic=self.topic1, title="Duplicate Title"
        )
        self.q_dup2 = Question.objects.create(
            topic=self.topic2, title="Duplicate Title"
        )

        self.other_subject = Subject.objects.create(user=self.other_user, name="Other")
        self.other_topic = Topic.objects.create(subject=self.other_subject, name="Other T")
        self.other_q = Question.objects.create(topic=self.other_topic, title="Other Secret")

        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def test_ai_chat_rejects_overlong_message(self):
        resp = self.client.post(
            "/ai/chat/",
            data=json.dumps({"message": "x" * 1001}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("1000 characters", resp.json()["error"])

    @patch("accounts.views.ask_gemini")
    def test_ai_chat_truncates_long_history(self, mock_ask):
        mock_ask.return_value = "Ok"
        long_entry = "Z" * 3000
        resp = self.client.post(
            "/ai/chat/",
            data=json.dumps(
                {
                    "message": "Summary?",
                    "conversation": [{"role": "user", "content": long_entry}],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        sent_prompt = mock_ask.call_args[0][0]
        self.assertNotIn("Z" * 1500, sent_prompt)

    def test_ai_add_question_difficulty_validation(self):
        resp_bad = self.client.post(
            "/ai/add-question/",
            data=json.dumps(
                {"topic": "Arrays", "title": "Valid Q", "difficulty": "Extreme"}
            ),
            content_type="application/json",
        )
        self.assertEqual(resp_bad.status_code, 400)

        resp_ok = self.client.post(
            "/ai/add-question/",
            data=json.dumps(
                {"topic": "Arrays", "title": "Valid Hard Q", "difficulty": "Hard"}
            ),
            content_type="application/json",
        )
        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(resp_ok.json()["difficulty"], "Hard")
        self.assertEqual(Question.objects.get(title="Valid Hard Q").difficulty, "Hard")

    def test_ai_mark_revision_validations_ownership_and_execution(self):
        # Unauthenticated
        self.assertEqual(
            Client()
            .post(
                "/ai/mark-revision/",
                data=json.dumps({"question": "Two Sum", "needs_revision": True}),
                content_type="application/json",
            )
            .status_code,
            302,
        )
        # Non-POST
        self.assertEqual(self.client.get("/ai/mark-revision/").status_code, 405)
        # Invalid JSON
        self.assertEqual(
            self.client.post(
                "/ai/mark-revision/", data="{bad", content_type="application/json"
            ).status_code,
            400,
        )
        # Non-dict
        self.assertEqual(
            self.client.post(
                "/ai/mark-revision/",
                data=json.dumps(["Two Sum"]),
                content_type="application/json",
            ).status_code,
            400,
        )
        # Missing question
        self.assertEqual(
            self.client.post(
                "/ai/mark-revision/",
                data=json.dumps({"needs_revision": True}),
                content_type="application/json",
            ).status_code,
            400,
        )
        # Invalid needs_revision type
        self.assertEqual(
            self.client.post(
                "/ai/mark-revision/",
                data=json.dumps({"question": "Two Sum", "needs_revision": "maybe"}),
                content_type="application/json",
            ).status_code,
            400,
        )
        # Other user's question blocked
        self.assertEqual(
            self.client.post(
                "/ai/mark-revision/",
                data=json.dumps(
                    {"question_id": self.other_q.id, "needs_revision": True}
                ),
                content_type="application/json",
            ).status_code,
            404,
        )
        # Ambiguous title rejected with topic list
        resp_ambig = self.client.post(
            "/ai/mark-revision/",
            data=json.dumps({"question": "Duplicate Title", "needs_revision": True}),
            content_type="application/json",
        )
        self.assertEqual(resp_ambig.status_code, 400)
        self.assertIn("Arrays", resp_ambig.json()["error"])
        self.assertIn("Hashing", resp_ambig.json()["error"])

        # Disambiguated by topic succeeds
        resp_disambig = self.client.post(
            "/ai/mark-revision/",
            data=json.dumps(
                {
                    "question": "Duplicate Title",
                    "topic": "Hashing",
                    "needs_revision": True,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(resp_disambig.status_code, 200)
        self.q_dup2.refresh_from_db()
        self.assertTrue(self.q_dup2.needs_revision)

        # Marking false updates last_revised_at
        resp_unmark = self.client.post(
            "/ai/mark-revision/",
            data=json.dumps(
                {
                    "question": "Duplicate Title",
                    "topic": "Hashing",
                    "needs_revision": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(resp_unmark.status_code, 200)
        self.q_dup2.refresh_from_db()
        self.assertFalse(self.q_dup2.needs_revision)
        self.assertIsNotNone(self.q_dup2.last_revised_at)

    def test_goal_target_validation_rejects_invalid_values(self):
        for bad_target in ["", "abc", "0", "-5"]:
            resp = self.client.post(
                "/goals/add/",
                data={"title": "Bad Goal", "target": bad_target},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "positive whole number")

        goal = Goal.objects.create(user=self.user, title="Good Goal", target=5)
        resp_edit = self.client.post(
            f"/goals/edit/{goal.id}/",
            data={"title": "Good Goal", "target": "not-an-int"},
        )
        self.assertEqual(resp_edit.status_code, 200)
        self.assertContains(resp_edit, "positive whole number")
        goal.refresh_from_db()
        self.assertEqual(goal.target, 5)

    def test_registration_validation_and_normalization(self):
        anon = Client()
        # Bad email
        resp_bad_email = anon.post(
            "/register/",
            data={
                "name": "Alice",
                "email": "not-an-email",
                "password": "StrongPassword123",
                "confirm-password": "StrongPassword123",
            },
        )
        self.assertEqual(resp_bad_email.status_code, 200)
        self.assertContains(resp_bad_email, "valid email")

        # Short password
        resp_short_pw = anon.post(
            "/register/",
            data={
                "name": "Alice",
                "email": "alice@example.com",
                "password": "short",
                "confirm-password": "short",
            },
        )
        self.assertEqual(resp_short_pw.status_code, 200)
        self.assertContains(resp_short_pw, "at least 8 characters")

        # Valid registration normalizes email
        resp_ok = anon.post(
            "/register/",
            data={
                "name": "  Alice  ",
                "email": "  ALICE@Example.COM ",
                "password": "StrongPassword123",
                "confirm-password": "StrongPassword123",
            },
        )
        self.assertEqual(resp_ok.status_code, 302)
        created = User.objects.get(username="alice@example.com")
        self.assertEqual(created.first_name, "Alice")
        self.assertEqual(created.email, "alice@example.com")

        # Duplicate email case-insensitive blocked
        resp_dup = anon.post(
            "/register/",
            data={
                "name": "Alice 2",
                "email": "alice@example.com",
                "password": "StrongPassword123",
                "confirm-password": "StrongPassword123",
            },
        )
        self.assertEqual(resp_dup.status_code, 200)
        self.assertContains(resp_dup, "already exists")

    def test_custom_error_templates_exist(self):
        t404 = get_template("404.html")
        t500 = get_template("500.html")
        self.assertIn("404", t404.render({}))
        self.assertIn("500", t500.render({}))


class UITemplateSmokeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
            first_name="Naitik",
        )
        self.subject = Subject.objects.create(user=self.user, name="DSA")
        self.topic = Topic.objects.create(subject=self.subject, name="Graphs")
        self.question = Question.objects.create(
            topic=self.topic,
            title="Number of Islands",
            difficulty="Medium",
            needs_revision=True,
        )
        self.note = Note.objects.create(
            user=self.user,
            subject=self.subject,
            topic=self.topic,
            title="BFS Pattern",
            content="Use a queue and visited set.",
        )
        self.goal = Goal.objects.create(
            user=self.user,
            title="Solve 10 Graph Problems",
            target=10,
            subject=self.subject,
            topic=self.topic,
        )
        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def test_auth_pages_render_with_demo_cta(self):
        anon = Client()
        login_resp = anon.get("/login/")
        self.assertEqual(login_resp.status_code, 200)
        self.assertContains(login_resp, "demo-login-btn")
        self.assertContains(login_resp, "Try Demo Account")

        reg_resp = anon.get("/register/")
        self.assertEqual(reg_resp.status_code, 200)
        self.assertContains(reg_resp, "Create Your Account")

    def test_dashboard_renders_base_charts_and_ai_drawer(self):
        resp = self.client.get("/dashboard/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="dashboard-chart-data"')
        self.assertContains(resp, 'id="subject-mastery-chart"')
        self.assertContains(resp, 'id="difficulty-breakdown-chart"')
        self.assertContains(resp, 'id="ai-launcher-btn"')
        self.assertContains(resp, 'id="ai-bar" class="ai-drawer"')
        self.assertContains(resp, 'class="ai-sidebar"')
        self.assertContains(resp, 'id="ai-new-chat-btn"')
        self.assertContains(resp, 'id="ai-sidebar-pulse"')
        self.assertContains(resp, 'id="ai-sidebar-subjects"')
        self.assertContains(resp, 'id="ai-sidebar-history"')
        self.assertContains(resp, 'id="ai-clear-btn"')
        self.assertContains(resp, 'id="ai-expand-btn"')
        self.assertContains(resp, 'aria-label="Expand AI Study Coach to full screen"')
        for direction in ("n", "s", "e", "w", "ne", "nw", "se", "sw"):
            self.assertContains(resp, f'data-resize="{direction}"')
        self.assertContains(resp, 'id="confirm-delete-modal"')
        self.assertContains(resp, 'id="logout-button"')

    def test_workspace_and_edit_pages_render_cleanly(self):
        urls = [
            f"/subjects/{self.subject.id}/",
            f"/subjects/{self.subject.id}/edit/",
            f"/topics/{self.topic.id}/",
            f"/topics/{self.topic.id}/edit/",
            f"/questions/{self.question.id}/edit/",
            f"/notes/{self.note.id}/edit/",
            "/revision/",
            "/goals/",
            "/goals/add/",
            f"/goals/edit/{self.goal.id}/",
        ]
        for url in urls:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Failed rendering {url}")
            self.assertContains(resp, 'id="ai-bar"')
            self.assertContains(resp, 'id="confirm-delete-modal"')

    def test_topic_and_revision_preserve_ajax_selectors(self):
        topic_resp = self.client.get(f"/topics/{self.topic.id}/")
        self.assertContains(topic_resp, "js-toggle-solved-form")
        self.assertContains(topic_resp, "js-toggle-revision-form")
        self.assertContains(topic_resp, "js-mark-revised-form")
        self.assertContains(topic_resp, f'data-question-id="{self.question.id}"')
        self.assertContains(topic_resp, f'data-goal-id="{self.goal.id}"')

        rev_resp = self.client.get("/revision/")
        self.assertContains(rev_resp, "js-mark-revised-form")
        self.assertContains(rev_resp, "js-toggle-revision-form")
        self.assertContains(rev_resp, f'data-question-id="{self.question.id}"')


class RateLimitingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
        )
        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def tearDown(self):
        cache.clear()

    @patch("accounts.views.ask_gemini")
    def test_ai_chat_rate_limit_normal_user(self, mock_ask):
        mock_ask.return_value = "Helpful answer"
        for idx in range(20):
            resp = self.client.post(
                "/ai/chat/",
                data=json.dumps({"message": f"Question {idx}"}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 200)

        blocked = self.client.post(
            "/ai/chat/",
            data=json.dumps({"message": "Question 21"}),
            content_type="application/json",
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(
            blocked.json()["error"],
            "Rate limit reached. Please wait a bit before sending more AI messages.",
        )

    @patch("accounts.views.ask_gemini")
    def test_ai_chat_rate_limit_demo_user(self, mock_ask):
        mock_ask.return_value = "Demo answer"
        demo_client = Client()
        demo_client.post("/login/demo/")

        for idx in range(5):
            resp = demo_client.post(
                "/ai/chat/",
                data=json.dumps({"message": f"Demo question {idx}"}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 200)

        blocked = demo_client.post(
            "/ai/chat/",
            data=json.dumps({"message": "Demo question 6"}),
            content_type="application/json",
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Rate limit reached", blocked.json()["error"])

    def test_login_and_register_rate_limiting_with_x_forwarded_for(self):
        anon = Client()
        forwarded_ip = "203.0.113.55, 10.0.0.2"

        for _ in range(20):
            resp = anon.post(
                "/login/",
                data={"email": "nobody@example.com", "password": "wrong"},
                HTTP_X_FORWARDED_FOR=forwarded_ip,
            )
            self.assertEqual(resp.status_code, 200)

        login_blocked = anon.post(
            "/login/",
            data={"email": "nobody@example.com", "password": "wrong"},
            HTTP_X_FORWARDED_FOR=forwarded_ip,
        )
        self.assertEqual(login_blocked.status_code, 429)
        self.assertContains(login_blocked, "Too many login attempts", status_code=429)

        # Separate IP is not blocked on login
        other_ip_resp = anon.post(
            "/login/",
            data={"email": "nobody@example.com", "password": "wrong"},
            HTTP_X_FORWARDED_FOR="198.51.100.7",
        )
        self.assertEqual(other_ip_resp.status_code, 200)

        # Register rate limit
        for _ in range(20):
            reg_resp = anon.post(
                "/register/",
                data={
                    "name": "Test",
                    "email": "bad-email",
                    "password": "short",
                    "confirm-password": "short",
                },
                HTTP_X_FORWARDED_FOR=forwarded_ip,
            )
            self.assertEqual(reg_resp.status_code, 200)

        reg_blocked = anon.post(
            "/register/",
            data={
                "name": "Test",
                "email": "bad-email",
                "password": "short",
                "confirm-password": "short",
            },
            HTTP_X_FORWARDED_FOR=forwarded_ip,
        )
        self.assertEqual(reg_blocked.status_code, 429)
        self.assertContains(reg_blocked, "Too many registration attempts", status_code=429)

    def test_demo_login_ip_rate_limit(self):
        demo_ip = "198.51.100.88"
        for _ in range(15):
            client = Client()
            resp = client.post("/login/demo/", HTTP_X_FORWARDED_FOR=demo_ip)
            self.assertEqual(resp.status_code, 302)

        blocked_client = Client()
        blocked = blocked_client.post("/login/demo/", HTTP_X_FORWARDED_FOR=demo_ip)
        self.assertEqual(blocked.status_code, 429)
        self.assertContains(blocked, "Too many demo sessions", status_code=429)

    @patch("accounts.views.ask_gemini")
    def test_demo_ai_ip_rate_limit_across_ephemeral_sessions(self, mock_ask):
        mock_ask.return_value = "Demo reply"
        demo_ip = "203.0.113.99"

        for session_idx in range(2):
            c = Client()
            self.assertEqual(
                c.post("/login/demo/", HTTP_X_FORWARDED_FOR=demo_ip).status_code, 302
            )
            for msg_idx in range(5):
                resp = c.post(
                    "/ai/chat/",
                    data=json.dumps({"message": f"S{session_idx} Q{msg_idx}"}),
                    content_type="application/json",
                    HTTP_X_FORWARDED_FOR=demo_ip,
                )
                self.assertEqual(resp.status_code, 200)

        # 3rd ephemeral demo session from the same IP hits the 10/hr IP demo cap
        c3 = Client()
        self.assertEqual(
            c3.post("/login/demo/", HTTP_X_FORWARDED_FOR=demo_ip).status_code, 302
        )
        blocked = c3.post(
            "/ai/chat/",
            data=json.dumps({"message": "Bypass attempt"}),
            content_type="application/json",
            HTTP_X_FORWARDED_FOR=demo_ip,
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Rate limit reached", blocked.json()["error"])


class EphemeralDemoSandboxTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        resp = self.client.post("/login/demo/")
        self.assertEqual(resp.status_code, 302)
        self.demo_user = get_user(self.client)
        self.assertTrue(is_ephemeral_demo_user(self.demo_user))
        self.assertTrue(is_demo_user(self.demo_user))

    def tearDown(self):
        cache.clear()

    def test_ephemeral_demo_users_are_isolated_and_support_full_crud_and_logout_cleanup(self):
        client2 = Client()
        client2.post("/login/demo/")
        demo_user_2 = get_user(client2)
        self.assertNotEqual(self.demo_user.id, demo_user_2.id)
        self.assertNotEqual(self.demo_user.username, demo_user_2.username)

        # Full CRUD works in isolated demo sandbox (including deleting items)
        subject = Subject.objects.filter(user=self.demo_user).first()
        topic = Topic.objects.filter(subject=subject).first()
        question = Question.objects.filter(topic=topic).first()
        note = Note.objects.filter(user=self.demo_user).first()
        goal = Goal.objects.filter(user=self.demo_user).first()

        self.assertEqual(
            self.client.post(f"/questions/{question.id}/delete/").status_code, 302
        )
        self.assertFalse(Question.objects.filter(id=question.id).exists())

        self.assertEqual(
            self.client.post(f"/notes/{note.id}/delete/").status_code, 302
        )
        self.assertFalse(Note.objects.filter(id=note.id).exists())

        self.assertEqual(
            self.client.post(f"/goals/delete/{goal.id}/").status_code, 302
        )
        self.assertFalse(Goal.objects.filter(id=goal.id).exists())

        self.assertEqual(
            self.client.post(f"/topics/{topic.id}/delete/").status_code, 302
        )
        self.assertFalse(Topic.objects.filter(id=topic.id).exists())

        self.assertEqual(
            self.client.post(f"/subjects/{subject.id}/delete/").status_code, 302
        )
        self.assertFalse(Subject.objects.filter(id=subject.id).exists())

        # Second demo visitor's sandbox remains completely intact
        self.assertEqual(Subject.objects.filter(user=demo_user_2).count(), 4)

        # Logging out deletes the ephemeral demo user and cascades its remaining items
        demo_id = self.demo_user.id
        logout_resp = self.client.post("/logout/")
        self.assertEqual(logout_resp.status_code, 302)
        self.assertFalse(User.objects.filter(id=demo_id).exists())
        self.assertEqual(Subject.objects.filter(user_id=demo_id).count(), 0)

    def test_cleanup_stale_demo_users_deletes_only_expired_ephemeral_users(self):
        shared_demo = ensure_demo_user_seeded()
        fresh_ephemeral = create_ephemeral_demo_user()
        stale_ephemeral = create_ephemeral_demo_user()

        User.objects.filter(id=stale_ephemeral.id).update(
            date_joined=timezone.now() - timedelta(hours=3)
        )

        cleanup_stale_demo_users(max_age_hours=2)

        self.assertFalse(User.objects.filter(id=stale_ephemeral.id).exists())
        self.assertTrue(User.objects.filter(id=fresh_ephemeral.id).exists())
        self.assertTrue(User.objects.filter(id=shared_demo.id).exists())


class SubjectProgressMathTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="math@example.com",
            email="math@example.com",
            password="StrongPassword123!",
        )

    def _create_subject_with_topic_counts(self, name, topic_specs):
        subject = Subject.objects.create(user=self.user, name=name)
        for t_idx, (total, solved) in enumerate(topic_specs):
            topic = Topic.objects.create(subject=subject, name=f"{name}-T{t_idx}")
            for q_idx in range(total):
                Question.objects.create(
                    topic=topic,
                    title=f"{name}-T{t_idx}-Q{q_idx}",
                    solved=(q_idx < solved),
                )
        return subject

    def test_subject_progress_matches_solved_over_total_ratio(self):
        # 1 / 7 solved across 3 topics -> round(14.285...) = 14%
        s1 = self._create_subject_with_topic_counts("Sub1", [(1, 0), (1, 0), (5, 1)])
        # 1 / 5 solved across 2 topics -> round(20.0) = 20%
        s2 = self._create_subject_with_topic_counts("Sub2", [(1, 1), (4, 0)])
        # 6 / 17 solved across 3 topics -> round(35.294...) = 35%
        s3 = self._create_subject_with_topic_counts("Sub3", [(4, 3), (6, 2), (7, 1)])
        # 0 / 0 empty subject -> 0%
        s4 = self._create_subject_with_topic_counts("Sub4", [])

        ctx = get_dashboard_context(self.user)
        by_id = {item["subject"].id: item["progress"] for item in ctx["subject_data"]}
        self.assertEqual(by_id[s1.id], 14)
        self.assertEqual(by_id[s2.id], 20)
        self.assertEqual(by_id[s3.id], 35)
        self.assertEqual(by_id[s4.id], 0)
        self.assertEqual(ctx["chart_data"]["subject_progress"], [14, 20, 35, 0])

        detail_ctx = get_subject_detail_context(self.user, s3)
        self.assertEqual(detail_ctx["subject_progress"], 35)


class CSRFAndAIServiceErrorTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username="student@example.com",
            email="student@example.com",
            password="StrongPassword123!",
        )
        self.client = Client()
        self.client.login(username="student@example.com", password="StrongPassword123!")

    def test_login_and_register_send_never_cache_headers(self):
        anon = Client()
        for url in ["/login/", "/register/"]:
            resp = anon.get(url)
            self.assertEqual(resp.status_code, 200)
            cache_ctrl = resp.headers.get("Cache-Control", "").lower()
            self.assertIn("no-store", cache_ctrl)
            self.assertIn("no-cache", cache_ctrl)

    def test_csrf_failure_renders_403_page_and_json_for_ajax(self):
        factory = RequestFactory()
        html_req = factory.post("/login/")
        html_resp = csrf_failure(html_req, reason="CSRF cookie not set.")
        self.assertEqual(html_resp.status_code, 403)
        self.assertIn("Session Refreshed", html_resp.content.decode("utf-8"))

        ajax_req = factory.post(
            "/ai/chat/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_ACCEPT="application/json",
        )
        ajax_resp = csrf_failure(ajax_req, reason="CSRF token missing.")
        self.assertEqual(ajax_resp.status_code, 403)
        self.assertIn("refresh the page", json.loads(ajax_resp.content)["error"])

    @patch("accounts.views.ask_gemini", side_effect=RuntimeError("boom"))
    def test_ai_chat_returns_structured_500_json_on_unexpected_exception(self, _mock):
        resp = self.client.post(
            "/ai/chat/",
            data=json.dumps({"message": "Hi"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 500)
        body = resp.json()
        self.assertIn("error", body)
        self.assertNotIn("boom", body["error"])

    @patch(
        "accounts.views.ask_gemini",
        side_effect=AIServiceError(UNAVAILABLE_MESSAGE, status_code=503),
    )
    def test_ai_chat_returns_503_json_when_gemini_unavailable(self, _mock):
        resp = self.client.post(
            "/ai/chat/",
            data=json.dumps({"message": "Hi"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["error"], UNAVAILABLE_MESSAGE)

    def test_ai_service_fallback_from_404_primary_to_secondary_model(self):
        mock_client = MagicMock()
        mock_chat_fallback = MagicMock()
        mock_chat_fallback.send_message.return_value = MagicMock(text="Fallback reply")

        def create_side_effect(model):
            if model == "gemini-3.8-flash":
                bad_chat = MagicMock()
                bad_chat.send_message.side_effect = Exception("404 NOT_FOUND: model not found")
                return bad_chat
            return mock_chat_fallback

        mock_client.chats.create.side_effect = create_side_effect

        with patch("accounts.ai_service.client", mock_client):
            reply = ask_gemini("Hello")
        self.assertEqual(reply, "Fallback reply")

    def test_ai_service_raises_429_when_all_models_hit_quota(self):
        mock_client = MagicMock()
        bad_chat = MagicMock()
        bad_chat.send_message.side_effect = Exception("429 RESOURCE_EXHAUSTED")
        mock_client.chats.create.return_value = bad_chat

        with patch("accounts.ai_service.client", mock_client):
            with self.assertRaises(AIServiceError) as ctx:
                ask_gemini("Hello")
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(ctx.exception.user_message, QUOTA_MESSAGE)

    def test_clean_env_strips_whitespace_and_quotes(self):
        with patch.dict(
            os.environ, {"GEMINI_API_KEY": '  "test-key-value"  '}, clear=False
        ):
            self.assertEqual(_clean_env("GEMINI_API_KEY"), "test-key-value")


class ProductionSettingsParsingTests(TestCase):
    def test_render_external_hostname_and_csrf_origins_merged(self):
        with patch.dict(
            os.environ,
            {
                "ALLOWED_HOSTS": "custom.example.com, localhost",
                "CSRF_TRUSTED_ORIGINS": "https://custom.example.com",
                "RENDER_EXTERNAL_HOSTNAME": "placement-tracker-demo.onrender.com",
            },
            clear=False,
        ):
            allowed_hosts, csrf_origins = _get_network_config()

        self.assertEqual(
            allowed_hosts,
            ["custom.example.com", "localhost", "placement-tracker-demo.onrender.com"],
        )
        self.assertEqual(
            csrf_origins,
            [
                "https://custom.example.com",
                "https://placement-tracker-demo.onrender.com",
            ],
        )

    def test_render_hostname_deduplicated_if_already_present(self):
        with patch.dict(
            os.environ,
            {
                "ALLOWED_HOSTS": "app.onrender.com",
                "CSRF_TRUSTED_ORIGINS": "https://app.onrender.com",
                "RENDER_EXTERNAL_HOSTNAME": "app.onrender.com",
            },
            clear=False,
        ):
            allowed_hosts, csrf_origins = _get_network_config()

        self.assertEqual(allowed_hosts, ["app.onrender.com"])
        self.assertEqual(csrf_origins, ["https://app.onrender.com"])


class AISidebarDataTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="sidebar@example.com",
            email="sidebar@example.com",
            password="StrongPassword123!",
        )
        self.other_user = User.objects.create_user(
            username="other_sidebar@example.com",
            email="other_sidebar@example.com",
            password="StrongPassword123!",
        )
        self.subject_dsa = Subject.objects.create(user=self.user, name="DSA")
        self.subject_dbms = Subject.objects.create(user=self.user, name="DBMS")
        self.topic_arrays = Topic.objects.create(
            subject=self.subject_dsa, name="Arrays"
        )
        self.topic_trees = Topic.objects.create(
            subject=self.subject_dsa, name="Trees"
        )
        self.topic_sql = Topic.objects.create(
            subject=self.subject_dbms, name="SQL"
        )

        # 7 total questions across user: 1 solved (round(1/7 * 100) == 14%), 2 revision
        Question.objects.create(
            topic=self.topic_arrays,
            title="Two Sum",
            solved=True,
            needs_revision=True,
        )
        Question.objects.create(
            topic=self.topic_arrays,
            title="3Sum",
            solved=False,
            needs_revision=False,
        )
        for idx in range(5):
            Question.objects.create(
                topic=self.topic_trees,
                title=f"Tree Q{idx}",
                solved=False,
                needs_revision=(idx == 0),
            )

        # Active goal (target=5 > solved=1) + Completed goal (target=1 <= solved=1)
        Goal.objects.create(
            user=self.user,
            title="Solve 5 DSA",
            target=5,
            subject=self.subject_dsa,
        )
        Goal.objects.create(
            user=self.user,
            title="Finish 1 Array",
            target=1,
            subject=self.subject_dsa,
            topic=self.topic_arrays,
        )

        # Other user's isolated data that must never leak
        other_subj = Subject.objects.create(
            user=self.other_user, name="Secret Other Subject"
        )
        other_topic = Topic.objects.create(
            subject=other_subj, name="Secret Other Topic"
        )
        Question.objects.create(
            topic=other_topic,
            title="Secret Question",
            solved=True,
            needs_revision=True,
        )
        Goal.objects.create(
            user=self.other_user,
            title="Secret Goal",
            target=10,
            subject=other_subj,
        )

        self.client = Client()
        self.client.login(
            username="sidebar@example.com", password="StrongPassword123!"
        )

    def test_requires_authentication_and_get_only(self):
        anon = Client()
        resp = anon.get("/ai/sidebar-data/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login/?next=/ai/sidebar-data/", resp.url)

        post_resp = self.client.post("/ai/sidebar-data/")
        self.assertEqual(post_resp.status_code, 405)

    def test_returns_accurate_pulse_and_subjects_scoped_to_user(self):
        resp = self.client.get("/ai/sidebar-data/")
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(resp.content)

        self.assertEqual(
            payload["pulse"],
            {
                "overall_pct": 14,
                "total_solved": 1,
                "total_questions": 7,
                "revision_count": 2,
                "active_goals_count": 1,
                "dashboard_url": "/dashboard/",
                "revision_url": "/revision/",
                "goals_url": "/goals/",
            },
        )

        subject_names = [s["name"] for s in payload["subjects"]]
        self.assertEqual(subject_names, ["DSA", "DBMS"])
        self.assertNotIn("Secret Other Subject", subject_names)

        dsa = payload["subjects"][0]
        self.assertEqual(dsa["id"], self.subject_dsa.id)
        self.assertEqual(dsa["url"], f"/subjects/{self.subject_dsa.id}/")
        self.assertEqual(dsa["solved"], 1)
        self.assertEqual(dsa["total"], 7)
        self.assertEqual(dsa["pct"], 14)
        self.assertEqual(
            [t["name"] for t in dsa["topics"]],
            ["Arrays", "Trees"],
        )
        self.assertEqual(dsa["topics"][0]["solved"], 1)
        self.assertEqual(dsa["topics"][0]["total"], 2)
        self.assertEqual(dsa["topics"][0]["url"], f"/topics/{self.topic_arrays.id}/")

        dbms = payload["subjects"][1]
        self.assertEqual(dbms["solved"], 0)
        self.assertEqual(dbms["total"], 0)
        self.assertEqual(dbms["pct"], 0)
        self.assertEqual(dbms["topics"][0]["name"], "SQL")

    def test_empty_tracker_returns_zeroed_pulse(self):
        User.objects.create_user(
            username="empty_sidebar@example.com",
            email="empty_sidebar@example.com",
            password="StrongPassword123!",
        )
        client = Client()
        client.login(
            username="empty_sidebar@example.com", password="StrongPassword123!"
        )
        resp = client.get("/ai/sidebar-data/")
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(resp.content)
        self.assertEqual(payload["pulse"]["overall_pct"], 0)
        self.assertEqual(payload["pulse"]["total_solved"], 0)
        self.assertEqual(payload["pulse"]["total_questions"], 0)
        self.assertEqual(payload["pulse"]["revision_count"], 0)
        self.assertEqual(payload["pulse"]["active_goals_count"], 0)
        self.assertEqual(payload["subjects"], [])
