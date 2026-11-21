from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .models import AwardSubmission, AwardVote, Match, ReplayRecording
from .tasks import fetch_match_replay_stats


@receiver(post_save, sender=AwardVote)
def award_vote_saved(sender, instance, **kwargs):
    """Recalculate results when a vote is saved"""
    instance.award.recalculate_results()


@receiver(post_delete, sender=AwardVote)
def award_vote_deleted(sender, instance, **kwargs):
    """Recalculate results when a vote is deleted"""
    instance.award.recalculate_results()


@receiver(post_save, sender=AwardSubmission)
def award_submission_submitted(sender, instance, **kwargs):
    """Recalculate results for all awards in the campaign when voting is submitted"""
    from .models import Award

    awards = Award.objects.filter(campaign=instance.campaign)
    for award in awards:
        award.recalculate_results()


@receiver(post_delete, sender=AwardSubmission)
def award_submission_deleted(sender, instance, **kwargs):
    """Recalculate results for all awards in the campaign when a submission is deleted"""
    from .models import Award

    awards = Award.objects.filter(campaign=instance.campaign)
    for award in awards:
        award.recalculate_results()


@receiver(post_save, sender=Match)
def schedule_fetch_match_replay_stats(sender, instance, **kwargs):
    """Analyze replay inputs only after a match is marked as played."""
    replays_changed = instance.tracker.has_changed('replays')
    just_marked_played = instance.tracker.has_changed('is_played') and instance.is_played
    if not instance.is_played or not (replays_changed or just_marked_played):
        return

    transaction.on_commit(lambda: fetch_match_replay_stats.delay(instance.pk))


@receiver(post_delete, sender=ReplayRecording)
def delete_archived_replay(sender, instance, using, **kwargs):
    if instance.replay_file:
        from .services.replay_storage import delete_unused_archive

        storage, name = instance.replay_file.storage, instance.replay_file.name
        transaction.on_commit(lambda: delete_unused_archive(storage, name, using), using=using)
