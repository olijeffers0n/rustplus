import time
from typing import Iterable, List, Coroutine, Set, Callable
from PIL import Image

from .camera_parser import Parser
from ..rustplus_proto import (
    AppCameraInput,
    Vector2,
    AppEmpty,
    AppRequest,
    AppCameraInfo,
    AppCameraRays,
    AppCameraSubscribe,
)
from ...structs import Vector
from .structures import CameraInfo, Entity, LimitedQueue


class CameraManager:

    ACTIVE_INSTANCE: "CameraManager | None" = None

    def __init__(
        self,
        rust_socket,
        cam_id: str,
        cam_info_message: AppCameraInfo,
        version: int = 1,
    ) -> None:
        self.rust_socket = rust_socket
        self._cam_id: str = cam_id
        self._version: int = version
        # Packets waiting to be decoded into the point cloud, and the newest one seen
        self._pending_packets: LimitedQueue = LimitedQueue(32)
        self._last_packet: AppCameraRays | None = None
        self._cam_info_message: CameraInfo = CameraInfo(cam_info_message)
        self._open: bool = True
        self.parser: Parser = Parser(
            self._cam_info_message.width,
            self._cam_info_message.height,
            self._cam_info_message.near_plane,
            self._cam_info_message.far_plane,
        )
        self.parser.terrain_map = getattr(rust_socket, "terrain_map", None)
        self.time_since_last_subscribe: float = time.time()
        self.frame_callbacks: Set[Callable[[Image.Image], Coroutine]] = set()
        CameraManager.ACTIVE_INSTANCE = self

    async def add_packet(self, packet: AppCameraRays) -> None:
        self._pending_packets.add(packet)
        self._last_packet = packet

        if len(self.frame_callbacks) == 0:
            return

        frame = await self._create_frame()

        for callback in self.frame_callbacks:
            await callback(frame)

    def on_frame_received(
        self, coro: Callable[[Image.Image], Coroutine]
    ) -> Callable[[Image.Image], Coroutine]:
        self.frame_callbacks.add(coro)
        return coro

    def has_frame_data(self) -> bool:
        return self._last_packet is not None

    async def _create_frame(
        self,
        render_entities: bool = True,
        entity_render_distance: float | int = float("inf"),
        max_entity_amount: float | int = float("inf"),
    ) -> Image.Image | None:
        if self._last_packet is None:
            return None

        if not self._open:
            raise Exception("Camera is closed")

        self.parser.terrain_map = getattr(self.rust_socket, "terrain_map", None)
        while len(self._pending_packets) > 0:
            self.parser.handle_camera_ray_data(self._pending_packets.pop())

        last_packet = self._last_packet

        return self.parser.render(
            render_entities,
            last_packet.entities,
            last_packet.vertical_fov,
            self._cam_info_message.far_plane,
            entity_render_distance,
            (
                max_entity_amount
                if max_entity_amount is not None
                else len(last_packet.entities)
            ),
        )

    async def get_frame(
        self,
        render_entities: bool = True,
        entity_render_distance: float | int = float("inf"),
        max_entity_amount: float | int = float("inf"),
    ) -> Image.Image | None:
        return await self._create_frame(
            render_entities, entity_render_distance, max_entity_amount
        )

    def can_move(self, control_type: int) -> bool:
        return self._cam_info_message.is_move_option_permissible(control_type)

    async def clear_movement(self) -> None:
        await self.send_combined_movement()

    async def send_actions(self, actions: Iterable[int]) -> None:
        await self.send_combined_movement(actions)

    async def send_mouse_movement(self, mouse_delta: Vector) -> None:
        await self.send_combined_movement(joystick_vector=mouse_delta)

    async def send_combined_movement(
        self, movements: Iterable[int] = None, joystick_vector: Vector = None
    ) -> None:
        if joystick_vector is None:
            joystick_vector = Vector()

        if movements is None:
            movements = []

        value = 0
        for movement in movements:
            value = value | movement

        app_request: AppRequest = await self.rust_socket._generate_request(0.01)
        cam_input = AppCameraInput()

        cam_input.buttons = value
        vector = Vector2()
        vector.x = joystick_vector.x
        vector.y = joystick_vector.y
        cam_input.mouse_delta = vector
        app_request.camera_input = cam_input

        await self.rust_socket.ws.send_message(app_request, True)

    async def exit_camera(self) -> None:
        app_request: AppRequest = await self.rust_socket._generate_request()
        app_request.camera_unsubscribe = AppEmpty()

        await self.rust_socket.ws.send_message(app_request, True)

        self._open = False
        self._pending_packets.clear()
        self._last_packet = None
        self.parser.reset_output()

    async def resubscribe(self) -> None:

        packet = await self.rust_socket._generate_request()
        subscribe = AppCameraSubscribe()
        subscribe.camera_id = self._cam_id
        subscribe.version = self._version
        packet.camera_subscribe = subscribe

        await self.rust_socket.ws.send_message(packet, True)

        self.time_since_last_subscribe = time.time()
        self._open = True
        self.ACTIVE_INSTANCE = self

    async def get_entities_in_frame(self) -> List[Entity]:
        if self._last_packet is None:
            return []

        return self._last_packet.entities

    async def get_distance_from_player(self) -> float:
        if self._last_packet is None:
            return float("inf")

        return self._last_packet.distance

    async def get_max_distance(self) -> float:
        return self._cam_info_message.far_plane
