from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from rest_framework import status
from rest_framework.test import APITestCase

from .models import Course, Cycle, MatchCandidate, Notification, Observation, Pairing, Signup, Template

User = get_user_model()


@override_settings(DEBUG=True)
class WorkflowTests(APITestCase):
    def setUp(self):
        call_command("seed_demo", stdout=StringIO())
        self.cycle = Cycle.objects.get(status="active")
        self.professor_a = User.objects.get(username="professor_a")
        self.professor_b = User.objects.get(username="professor_b")
        self.committee = User.objects.get(username="committee_demo")
        self.professor_a_course = Course.objects.get(instructor=self.professor_a, course_number="2337")

    def as_user(self, user):
        self.client.defaults["HTTP_X_DEMO_USERNAME"] = user.username

    def released_signup(self):
        signup = Signup.objects.create(user=self.professor_a, cycle=self.cycle, course=self.professor_a_course,
                                       matches_released_at=timezone.now())
        MatchCandidate.objects.create(signup=signup, observer=self.professor_b)
        return signup

    def future_dates(self, count):
        start = timezone.now() + timedelta(days=1)
        return [(start + timedelta(hours=i)).isoformat() for i in range(count)]

    def test_observer_can_sign_after_the_visit(self):
        pairing = Pairing.objects.create(cycle=self.cycle, observer=self.professor_b, observee=self.professor_a,
                                         course=self.professor_a_course, status="confirmed",
                                         confirmed_datetime=timezone.now() - timedelta(hours=1))
        template = Template.objects.create(name="Peer observation", type="observation", status="published",
                                           questions=[{"id": "clarity", "text": "Clarity", "type": "rating",
                                                       "required": True, "min": 1, "max": 5}])
        observation = Observation.objects.create(pairing=pairing, template=template, responses={"clarity": 4})
        self.as_user(self.professor_b)

        response = self.client.post(f"/api/observations/{observation.pk}/sign/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "awaiting_observee_signature")

    def test_new_signup_after_the_deadline_is_rejected(self):
        Cycle.objects.filter(pk=self.cycle.pk).update(signup_deadline=timezone.localdate() - timedelta(days=1))
        self.as_user(self.professor_a)

        response = self.client.post("/api/signups/", {"course_id": self.professor_a_course.pk}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Signup.objects.exists())

    def test_invitation_needs_four_to_eight_dates(self):
        self.released_signup()
        Cycle.objects.filter(pk=self.cycle.pk).update(
            observation_deadline=timezone.localdate() + timedelta(days=30)
        )
        self.as_user(self.professor_a)

        too_few = self.client.post("/api/invitations/send/",
                                   {"observer_id": self.professor_b.pk, "proposed_datetimes": self.future_dates(3)},
                                   format="json")
        enough = self.client.post("/api/invitations/send/",
                                  {"observer_id": self.professor_b.pk, "proposed_datetimes": self.future_dates(4)},
                                  format="json")

        self.assertEqual(too_few.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(enough.status_code, status.HTTP_201_CREATED)

    def test_ineligible_observers_cannot_be_released(self):
        signup = Signup.objects.create(user=self.professor_a, cycle=self.cycle, course=self.professor_a_course)
        self.as_user(self.committee)
        pool = self.client.get(f"/api/committee/signups/{signup.pk}/candidate-pool/").data["candidates"]
        eligible = [c["id"] for c in pool if c["eligible"]]
        ineligible = [c["id"] for c in pool if not c["eligible"]]
        self.assertTrue(eligible and ineligible)

        rejected = self.client.post(f"/api/committee/signups/{signup.pk}/release-candidates/",
                                    {"observer_ids": [eligible[0], ineligible[0]]}, format="json")
        released = self.client.post(f"/api/committee/signups/{signup.pk}/release-candidates/",
                                    {"observer_ids": eligible[:5]}, format="json")

        self.assertEqual(rejected.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Not eligible", rejected.data["detail"])
        self.assertEqual(released.status_code, status.HTTP_200_OK)

    def test_observers_qualify_by_teaching_the_level_in_the_last_two_years(self):
        recent = User.objects.get(username="professor_e")
        old = User.objects.get(username="professor_f")
        for instructor, year in ((recent, 2024), (old, 2023)):
            Course.objects.create(department=self.professor_a_course.department, instructor=instructor,
                                  course_number="2340", section="001", course_level=2000,
                                  schedule="F 9:00 AM - 10:15 AM", semester="Fall", year=year)
        signup = Signup.objects.create(user=self.professor_a, cycle=self.cycle, course=self.professor_a_course)
        self.as_user(self.committee)

        pool = self.client.get(f"/api/committee/signups/{signup.pk}/candidate-pool/").data["candidates"]
        eligible = {c["id"]: c["eligible"] for c in pool}

        self.assertTrue(eligible[recent.pk])
        self.assertFalse(eligible[old.pk])

    def test_committee_members_are_not_observer_candidates(self):
        signup = Signup.objects.create(user=self.professor_a, cycle=self.cycle, course=self.professor_a_course)
        self.as_user(self.committee)

        pool = self.client.get(f"/api/committee/signups/{signup.pk}/candidate-pool/")
        release = self.client.post(f"/api/committee/signups/{signup.pk}/release-candidates/",
                                   {"observer_ids": [self.committee.pk]}, format="json")

        self.assertNotIn(self.committee.pk, [c["id"] for c in pool.data["candidates"]])
        self.assertEqual(release.status_code, status.HTTP_400_BAD_REQUEST)

    def confirmed_pairing(self):
        signup = self.released_signup()
        pairing = Pairing.objects.create(cycle=self.cycle, observer=self.professor_b, observee=self.professor_a,
                                         course=self.professor_a_course, status="confirmed",
                                         confirmed_datetime=timezone.now() + timedelta(days=2))
        return signup, pairing

    def cancel_match(self, signup):
        return self.client.post(f"/api/committee/signups/{signup.pk}/cancel-match/")

    def test_committee_can_cancel_a_confirmed_match(self):
        signup, pairing = self.confirmed_pairing()
        self.as_user(self.committee)

        response = self.cancel_match(signup)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(Pairing.objects.filter(pk=pairing.pk).exists())
        self.assertFalse(MatchCandidate.objects.filter(signup=signup).exists())
        signup.refresh_from_db()
        self.assertIsNone(signup.course_id)
        self.assertIsNone(signup.matches_released_at)
        for person in (self.professor_a, self.professor_b):
            self.assertTrue(Notification.objects.filter(user=person, title__contains="cancelled").exists())

    def test_observee_can_pick_a_course_after_the_deadline_once_cancelled(self):
        signup, _ = self.confirmed_pairing()
        self.as_user(self.committee)
        self.cancel_match(signup)
        Cycle.objects.filter(pk=self.cycle.pk).update(signup_deadline=timezone.localdate() - timedelta(days=1))
        self.as_user(self.professor_a)

        response = self.client.patch("/api/signups/course/", {"course_id": self.professor_a_course.pk}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_signed_observations_cannot_be_cancelled(self):
        signup, pairing = self.confirmed_pairing()
        template = Template.objects.create(name="Peer observation", type="observation", status="published", questions=[])
        Observation.objects.create(pairing=pairing, template=template, observer_signed=True)
        self.as_user(self.committee)

        response = self.cancel_match(signup)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(Pairing.objects.filter(pk=pairing.pk).exists())

    def test_faculty_cannot_cancel_matches(self):
        signup, pairing = self.confirmed_pairing()
        self.as_user(self.professor_b)

        response = self.cancel_match(signup)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(Pairing.objects.filter(pk=pairing.pk).exists())
