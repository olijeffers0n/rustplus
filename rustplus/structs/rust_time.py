from .serialization import Serializable

from ..remote.rustplus_proto import AppTime
from ..utils import convert_time


class RustTime(Serializable):
    def __init__(self, time: AppTime) -> None:
        self._day_length: float = time.day_length_minutes
        self._sunrise: str = convert_time(time.sunrise)
        self._sunset: str = convert_time(time.sunset)
        self._time: str = convert_time(time.time)
        self._raw_time: float = time.time
        self._time_scale: float = time.time_scale
        self._day: int = time.day
        self._month: int = time.month
        self._year: int = time.year

    @property
    def day_length(self) -> float:
        return self._day_length

    @property
    def sunrise(self) -> str:
        return self._sunrise

    @property
    def sunset(self) -> str:
        return self._sunset

    @property
    def time(self) -> str:
        return self._time

    @property
    def raw_time(self) -> float:
        return self._raw_time

    @property
    def time_scale(self) -> float:
        return self._time_scale

    @property
    def day(self) -> int:
        return self._day

    @property
    def month(self) -> int:
        return self._month

    @property
    def year(self) -> int:
        return self._year

    def __str__(self) -> str:
        return "RustTime[day_length={}, sunrise={}, sunset={}, time={}, raw_time={}, time_scale={}, day={}, month={}, year={}]]".format(
            self._day_length,
            self._sunrise,
            self._sunset,
            self._time,
            self._raw_time,
            self._time_scale,
            self._day,
            self._month,
            self._year,
        )
