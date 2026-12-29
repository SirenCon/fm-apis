from datetime import date
from typing import Any, Dict, List

from registration.models import Attendee, AttendeeOptions, BanList, Event


def get_attendee_age(attendee: Attendee):
    born = attendee.birthdate
    today = date.today()
    age = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    return age


def check_ban_list(firstName, lastName, email):
    return BanList.objects.filter(
        firstName__iexact=firstName, lastName__iexact=lastName, email__iexact=email
    ).exists()


def check_if_option_is_sold_out(option) -> bool:
    event = Event.objects.get(default=True)

    total_sold = AttendeeOptions.objects.filter(
        orderItem__badge__event__name=event.name,
        option__optionName=option.optionName,
    ).count()

    return total_sold >= option.quantity
