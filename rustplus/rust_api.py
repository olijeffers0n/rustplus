import asyncio
from collections import defaultdict
from datetime import datetime, timezone
from importlib import resources
from io import BytesIO
from typing import List
import logging
from PIL import Image

from .commands import CommandOptions
from .identification import ServerDetails
from .remote.camera import CameraManager
from .remote.camera.terrain_map import TerrainMap
from .remote.rustplus_proto import (
    AppRequest,
    AppEmpty,
    AppSendMessage,
    AppSetEntityValue,
    AppPromoteToLeader,
    AppCameraSubscribe,
    AppMapMonument,
    AppFlag,
    AppGetNexusAuth,
    AppTeamKick,
)
from .remote.websocket import RustWebsocket
from .structs import (
    RustTime,
    RustInfo,
    RustChatMessage,
    RustTeamInfo,
    RustMarker,
    RustMap,
    RustEntityInfo,
    RustContents,
    RustItem,
    RustClanInfo,
    RustClanMessage,
    RustAuthDetails,
)
from .structs.rust_error import RustError
from .utils import (
    translate_id_to_stack,
    generate_grid,
    fetch_avatar_icon,
    format_coord,
    convert_marker,
    convert_monument_to_image,
)
from .remote.ratelimiter import RateLimiter
from .utils.utils import error_present


class RustSocket:

    def __init__(
        self,
        server_details: ServerDetails,
        ratelimiter: RateLimiter | None = None,
        command_options: CommandOptions | None = None,
        debug: bool = False,
    ) -> None:
        self.server_details = server_details
        self.command_options = command_options
        self.logger = logging.getLogger("rustplus.py")

        if not self.logger.handlers:
            console_handler = logging.StreamHandler()
            console_handler.setLevel(logging.DEBUG)
            console_handler.setFormatter(
                logging.Formatter(
                    "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
                )
            )
            self.logger.addHandler(console_handler)
            self.logger.setLevel(logging.DEBUG)

        self.ws = RustWebsocket(
            self.server_details,
            self.command_options,
            debug,
        )
        self.seq = 1

        # Cached on connect, from get_info
        self.server_info: RustInfo | None = None
        self.terrain_map: TerrainMap | None = None
        self.map_margin: int = TerrainMap.DEFAULT_MARGIN

        if ratelimiter:
            self.ratelimiter = ratelimiter
        else:
            self.ratelimiter = RateLimiter()

        self.ratelimiter.add_socket(
            self.server_details,
            RateLimiter.SOCKET_LIMIT,
            RateLimiter.SOCKET_LIMIT,
            1,
            RateLimiter.SOCKET_REFRESH_AMOUNT,
        )

    async def _handle_ratelimit(self, tokens) -> None:
        while True:
            if await self.ratelimiter.can_consume(self.server_details, tokens):
                await self.ratelimiter.consume(self.server_details, tokens)
                break

            await asyncio.sleep(
                await self.ratelimiter.get_estimated_delay_time(
                    self.server_details, tokens
                )
            )

    async def _generate_request(self, tokens=1) -> AppRequest:
        await self._handle_ratelimit(tokens)

        app_request = AppRequest()
        app_request.seq = self.seq
        self.seq += 1
        app_request.player_id = self.server_details.player_id
        app_request.player_token = self.server_details.player_token

        return app_request

    async def connect(self) -> bool:
        if await self.ws.connect():
            await self._load_server_info()  # Also wakes up the connection
            return True
        return False

    async def _load_server_info(self) -> None:
        info = await self.get_info()
        if isinstance(info, RustError):
            self.logger.warning(f"Could not get server info on connect: {info}")
            return

        self.server_info = info

        if not info.map_image_url:
            return

        try:
            self.terrain_map = await TerrainMap.download(
                info.map_image_url, info.size, self.map_margin
            )
        except Exception as e:
            self.terrain_map = None
            self.logger.warning(f"Could not load the map image for cameras: {e}")

    async def disconnect(self) -> None:
        await self.ws.disconnect()

    @staticmethod
    async def hang() -> None:
        """
        This Will permanently put your script into a state of 'hanging' Cannot be Undone. Only do this in scripts
        using commands

        returns Nothing, This will never return
        """

        while True:
            await asyncio.sleep(1)

    async def get_time(self) -> RustTime | RustError:
        """
        Gets the current in-game time from the server.

        :returns RustTime: The Time
        """

        packet = await self._generate_request()
        packet.get_time = AppEmpty()
        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("get_time", "No response received")

        if error_present(response):
            return RustError("get_time", response.response.error.error)

        return RustTime(response.response.time)

    async def send_team_message(self, message: str) -> None:
        """
        Sends a message to the in-game team chat

        :param message: The string message to send
        """

        packet = await self._generate_request(tokens=2)
        send_message = AppSendMessage()
        send_message.message = message
        packet.send_team_message = send_message

        await self.ws.send_message(packet, True)

    async def get_info(self) -> RustInfo | RustError:
        """
        Gets information on the Rust Server
        :return: RustInfo - The info of the server
        """
        packet = await self._generate_request()
        packet.get_info = AppEmpty()
        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("get_info", "No response received")

        if error_present(response):
            return RustError("get_info", response.response.error.error)

        return RustInfo(response.response.info)

    async def get_team_chat(self) -> List[RustChatMessage] | RustError:
        """
        Gets the team chat from the server

        :return List[RustChatMessage]: The chat messages in the team chat
        """
        packet = await self._generate_request()
        packet.get_team_chat = AppEmpty()
        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("get_team_chat", "No response received")

        if error_present(response):
            return RustError("get_team_chat", response.response.error.error)

        return [
            RustChatMessage(message) for message in response.response.team_chat.messages
        ]

    async def get_team_info(self) -> RustTeamInfo | RustError:
        """
        Gets Information on the members of your team

        :return RustTeamInfo: The info of your team
        """
        packet = await self._generate_request()
        packet.get_team_info = AppEmpty()
        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("get_team_info", "No response received")

        if error_present(response):
            return RustError("get_team_info", response.response.error.error)

        return RustTeamInfo(response.response.team_info)

    async def get_markers(self) -> List[RustMarker] | RustError:
        """
        Gets all the map markers from the server

        :return List[RustMarker]: All the markers on the map
        """
        packet = await self._generate_request()
        packet.get_map_markers = AppEmpty()
        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("get_markers", "No response received")

        if error_present(response):
            return RustError("get_markers", response.response.error.error)

        return [RustMarker(marker) for marker in response.response.map_markers.markers]

    async def get_map(
        self,
        add_icons: bool = False,
        add_events: bool = False,
        add_vending_machines: bool = False,
        add_team_positions: bool = False,
        override_images: dict | None = None,
        add_grid: bool = False,
    ) -> Image.Image | RustError:
        """
        Gets an image of the map from the server with the specified additions

        :param add_icons: To add the monument icons
        :param add_events: To add the Event icons
        :param add_vending_machines: To add the vending icons
        :param add_team_positions: To add the team positions
        :param override_images: To override the images pre-supplied with RustPlus.py
        :param add_grid: To add the grid to the map
        :return Image: PIL Image
        """

        if override_images is None:
            override_images = {}

        server_info = await self.get_info()
        if isinstance(server_info, RustError):
            return server_info

        map_size = server_info.size

        packet = await self._generate_request(5)
        packet.get_map = AppEmpty()
        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("get_map", "No response received")

        if error_present(response):
            return RustError("get_map", response.response.error.error)

        map_packet = response.response.map
        monuments: List[AppMapMonument] = map_packet.monuments

        try:
            output = Image.open(BytesIO(map_packet.jpg_image))
        except Exception as e:
            self.logger.error(f"Error opening image: {e}")
            return RustError("get_map", str(e))

        output = output.crop(
            (500, 500, map_packet.height - 500, map_packet.width - 500)
        )
        output = output.resize((map_size, map_size), Image.Resampling.LANCZOS).convert(
            "RGBA"
        )

        if add_grid:
            output.paste(grid := generate_grid(map_size), (5, 5), grid)

        if add_icons or add_events or add_vending_machines:
            map_markers = (
                await self.get_markers() if add_events or add_vending_machines else []
            )

            if isinstance(map_markers, RustError):
                return map_markers

            if add_icons:
                for monument in monuments:
                    if str(monument.token) == "DungeonBase":
                        continue
                    if "underwater-lab-base" in str(monument.token):
                        # An underwater lab's interior modules (moon pools, etc.) are
                        # reported as separate markers next to the lab; they aren't
                        # standalone monuments, so don't draw them.
                        continue

                    if monument.token in override_images:
                        icon = override_images[monument.token].resize((150, 150))
                    else:
                        icon = convert_monument_to_image(monument.token)

                    output.paste(
                        icon,
                        (format_coord(int(monument.x), int(monument.y), map_size)),
                        icon,
                    )

            if add_vending_machines:
                with resources.path("rustplus.icons", "vending_machine.png") as path:
                    vending_machine = Image.open(path).convert("RGBA")
                    vending_machine = vending_machine.resize((100, 100))

            for marker in map_markers:
                if add_events:
                    if marker.type in RustMarker.Events:
                        icon = convert_marker(int(marker.type), marker.rotation)
                        if marker.type == 6:
                            x, y = marker.x, marker.y
                            y = min(max(y, 0), map_size)
                            x = min(max(x, 0), map_size - 75 if x > map_size else x)
                            output.paste(icon, (int(x), map_size - int(y)), icon)
                        else:
                            output.paste(
                                icon,
                                (format_coord(int(marker.x), int(marker.y), map_size)),
                                icon,
                            )

                if add_vending_machines and marker.type == 3:
                    output.paste(
                        vending_machine,
                        (int(marker.x) - 50, map_size - int(marker.y) - 50),
                        vending_machine,
                    )

        if add_team_positions:
            team = await self.get_team_info()
            if team is not None:
                for member in team.members:
                    if not member.is_alive:
                        continue

                    output.paste(
                        avatar := await fetch_avatar_icon(
                            member.steam_id, member.is_online
                        ),
                        format_coord(int(member.x), int(member.y), server_info.size),
                        avatar,
                    )

        return output

    async def get_map_info(self) -> RustMap | RustError:
        """
        Gets the raw map data from the server

        :return RustMap: The raw map of the server
        """
        packet = await self._generate_request(tokens=5)
        packet.get_map = AppEmpty()
        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("get_map_info", "No response received")

        if error_present(response):
            return RustError("get_map_info", response.response.error.error)

        return RustMap(response.response.map)

    async def get_entity_info(self, eid: int) -> RustEntityInfo | RustError:
        """
        Gets entity info from the server

        :param eid: The Entities ID
        :return RustEntityInfo: The entity Info
        """
        packet = await self._generate_request()
        packet.get_entity_info = AppEmpty()
        packet.entity_id = eid
        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("get_entity_info", "No response received")

        if error_present(response):
            return RustError("get_entity_info", response.response.error.error)

        return RustEntityInfo(response.response.entity_info)

    async def set_entity_value(self, eid: int, value: bool = False) -> None:
        """
        Turns off a given smart switch by entity ID

        :param eid: The Entities ID
        :param value: The value to set
        :return None:
        """
        packet = await self._generate_request()
        set_value = AppSetEntityValue()
        set_value.value = value
        packet.set_entity_value = set_value
        packet.entity_id = eid

        await self.ws.send_message(packet, True)

    async def set_subscription_to_entity(self, eid: int, value: bool = True) -> None:
        """
        Subscribes to an entity for events

        :param eid: The Entities ID
        :param value: The value to set the subscription to
        :return None:
        """
        packet = await self._generate_request()
        flag = AppFlag()
        flag.value = value
        packet.set_subscription = flag
        packet.entity_id = eid

        await self.ws.send_message(packet, True)

    async def check_subscription_to_entity(self, eid: int) -> bool | RustError:
        """
        Checks if you are subscribed to an entity

        :param eid: The Entities ID
        :return bool: If you are subscribed
        """
        packet = await self._generate_request()
        packet.check_subscription = AppEmpty()
        packet.entity_id = eid
        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("check_subscription_to_entity", "No response received")

        if error_present(response):
            return RustError(
                "check_subscription_to_entity", response.response.error.error
            )

        return response.response.flag.value

    async def promote_to_team_leader(self, steamid: int) -> None:
        """
        Promotes a given user to the team leader by their 64-bit Steam ID

        :param steamid: The SteamID of the player to promote
        :return None:
        """
        packet = await self._generate_request()
        promote_packet = AppPromoteToLeader()
        promote_packet.steam_id = steamid
        packet.promote_to_leader = promote_packet

        await self.ws.send_message(packet, True)

    async def get_contents(
        self, eid: int, combine_stacks: bool = False
    ) -> RustContents | RustError:
        """
        Gets the contents of a storage monitor-attached container

        :param eid: The EntityID Of the storage Monitor
        :param combine_stacks: Whether to combine alike stacks together
        :return RustContents: The contents on the monitor
        """
        returned_data = await self.get_entity_info(eid)

        if isinstance(returned_data, RustError):
            return returned_data

        target_time = datetime.fromtimestamp(
            int(returned_data.protection_expiry), tz=timezone.utc
        )
        difference = target_time - datetime.now(timezone.utc)

        items = []

        for item in returned_data.items:
            items.append(
                RustItem(
                    translate_id_to_stack(item.item_id),
                    item.item_id,
                    item.quantity,
                    item.item_is_blueprint,
                )
            )

        if combine_stacks:
            merged_map = defaultdict(tuple)

            for item in items:
                data = merged_map[str(item.item_id)]
                if data:
                    count = int(data[0]) + int(item.quantity)
                    merged_map[str(item.item_id)] = (count, bool(item.is_blueprint))
                else:
                    merged_map[str(item.item_id)] = (
                        int(item.quantity),
                        bool(item.is_blueprint),
                    )

            items = []
            for key in merged_map.keys():
                items.append(
                    RustItem(
                        translate_id_to_stack(key),
                        key,
                        int(merged_map[key][0]),
                        bool(merged_map[key][1]),
                    )
                )

        return RustContents(difference, bool(returned_data.has_protection), items)

    async def get_camera_manager(self, cam_id: str, version: int = 1) -> CameraManager | RustError:
        """
        Gets a camera manager for a given camera ID

        NOTE: This will override the current camera manager if one exists for the given ID so you cannot have multiple

        :param cam_id: The ID of the target camera
        :return CameraManager: The camera manager
        :raises RequestError: If the camera is not found, or you cannot access it. See reason for more info
        """
        packet = await self._generate_request()
        subscribe = AppCameraSubscribe()
        subscribe.camera_id = cam_id
        subscribe.version = version
        packet.camera_subscribe = subscribe
        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("get_camera_manager", "No response received")

        if error_present(response):
            return RustError("get_camera_manager", response.response.error.error)

        return CameraManager(
            self, cam_id, response.response.camera_subscribe_info, version
        )

    async def get_clan_info(self) -> RustClanInfo | RustError:
        """
        Gets the clan information for the player's current clan.

        :return RustClanInfo: The clan information
        """
        packet = await self._generate_request(tokens=1)
        packet.get_clan_info = AppEmpty()
        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("get_clan_info", "No response received")

        if error_present(response):
            return RustError("get_clan_info", response.response.error.error)

        return RustClanInfo(response.response.clan_info.clan_info)

    async def get_clan_chat(self) -> List[RustClanMessage] | RustError:
        """
        Gets the clan chat for the player's current clan.

        :return List[RustClanMessage]: The clan chat
        """
        packet = await self._generate_request(tokens=1)
        packet.get_clan_chat = AppEmpty()
        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("get_clan_chat", "No response received")

        if error_present(response):
            return RustError("get_clan_chat", response.response.error.error)

        return [
            RustClanMessage(message) for message in response.response.clan_chat.messages
        ]

    async def send_clan_message(self, message: str) -> None:
        """
        Sends a message to the in-game clan chat

        :param message: The string message to send
        """

        packet = await self._generate_request(tokens=2)
        send_message = AppSendMessage()
        send_message.message = message
        packet.send_clan_message = send_message

        await self.ws.send_message(packet, True)

    async def set_clan_motd(self, message: str) -> None:
        """
        Sets the clan's message of the day

        :param message: The string message to set as the clan's message of the day
        """

        packet = await self._generate_request()
        send_message = AppSendMessage()
        send_message.message = message
        packet.set_clan_motd = send_message

        await self.ws.send_message(packet, True)

    async def get_nexus_auth(self, app_key: str) -> RustAuthDetails | RustError:
        """
        Gets the auth for a server. Does not require that the player token of this RustSocket is set correctly.

        :param app_key: The app key to use. I do not know how you would get this currently, without owning the server.
        """

        packet = await self._generate_request()
        send_message = AppGetNexusAuth()
        send_message.app_key = app_key
        packet.get_nexus_auth = send_message

        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("get_nexus_auth", "No response received")

        if error_present(response):
            return RustError("get_nexus_auth", response.response.error.error)

        return RustAuthDetails(
            response.response.nexus_auth.server_id,
            response.response.nexus_auth.player_token,
        )

    async def kick_from_team(self, steamid: int) -> None | RustError:
        """
        Kicks a player from the team by their 64-bit Steam ID

        :param steamid: The SteamID of the player to kick
        :return None:
        """
        packet = await self._generate_request()
        kick_packet = AppTeamKick()
        kick_packet.steamid = steamid
        packet.kick_from_team = kick_packet

        response = await self.ws.send_and_get(packet)

        if response is None:
            return RustError("kick_from_team", "No response received")

        if error_present(response):
            return RustError("kick_from_team", response.response.error.error)

        return None
