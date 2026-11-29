from ..remote.rustplus_proto import AppInfo
from .serialization import Serializable


class RustInfo(Serializable):
    def __init__(self, data: AppInfo) -> None:
        self._name: str = data.name
        self._url: str = data.url
        self._header_image: str = data.header_image
        self._map: str = data.map
        self._size: int = data.map_size
        self._wipe_time: int = data.wipe_time
        self._players: int = data.players
        self._max_players: int = data.max_players
        self._queued_players: int = data.queued_players
        self._seed: int = data.seed
        self._logo_image: str = data.logo_image
        self._nexus: str = data.nexus
        self._nexus_id: int = data.nexus_id
        self._nexus_zone: str = data.nexus_zone
        self._level_url: str = data.level_url
        self._map_image_url: str = data.map_image_url
        self._change_set: str = data.change_set
        self._branch: str = data.branch
        self._build_date: int = data.build_date

    @property
    def url(self) -> str:
        return self._url

    @property
    def name(self) -> str:
        return self._name

    @property
    def map(self) -> str:
        return self._map

    @property
    def size(self) -> int:
        return self._size

    @property
    def players(self) -> int:
        return self._players

    @property
    def max_players(self) -> int:
        return self._max_players

    @property
    def queued_players(self) -> int:
        return self._queued_players

    @property
    def seed(self) -> int:
        return self._seed

    @property
    def wipe_time(self) -> int:
        return self._wipe_time

    @property
    def header_image(self) -> str:
        return self._header_image

    @property
    def logo_image(self) -> str:
        return self._logo_image

    @property
    def nexus(self) -> str:
        return self._nexus

    @property
    def nexus_id(self) -> int:
        return self._nexus_id

    @property
    def nexus_zone(self) -> str:
        return self._nexus_zone

    @property
    def level_url(self) -> str:
        return self._level_url

    @property
    def map_image_url(self) -> str:
        return self._map_image_url

    @property
    def change_set(self) -> str:
        return self._change_set

    @property
    def branch(self) -> str:
        return self._branch

    @property
    def build_date(self) -> int:
        return self._build_date

    def __str__(self) -> str:
        return (
            "RustInfo[url={}, name={}, map={}, size={}, players={}, max_players={}, queued_players={}, seed={}, "
            "wipe_time={}, header_image={}, logo_image={}, nexus={}, nexus_id={}, nexus_zone={}, level_url={}, map_image_url={}, change_set={}, branch={}, build_date={}]".format(
                self._url,
                self._name,
                self._map,
                self._size,
                self._players,
                self._max_players,
                self._queued_players,
                self._seed,
                self._wipe_time,
                self._header_image,
                self._logo_image,
                self._nexus,
                self._nexus_id,
                self._nexus_zone,
                self._level_url,
                self._map_image_url,
                self._change_set,
                self._branch,
                self._build_date,
            )
        )
