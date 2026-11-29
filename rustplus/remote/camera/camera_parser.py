import math
from importlib import resources
from math import radians, tan
import random
from typing import Tuple, List, Any, Dict
import betterproto
import numpy as np
from scipy.spatial import ConvexHull
from PIL import Image, ImageDraw, ImageFont

from .lidar_decoder import (
    MAX_DISTANCE,
    decode_legacy,
    decode_packed,
    generate_tiled_positions,
    sample_jitter,
)
from .structures import Entity, Vector3
from .terrain_map import TerrainMap

SCIENTIST_COLOUR = "#3098f2"
PLAYER_COLOUR = "#fa2828"
TREE_COLOUR = "#03ad15"
FONT_PATH = "rustplus.utils.fonts"

# Lidar look, taken from the official client's point shader. Terrain (material 1) is coloured
# from the server's map image when one is loaded; the client's palette entry for it is a pinkish
# grey, so a grass green stands in when there is no map.
TERRAIN_MATERIAL = 1
# Rays that hit players. Hidden, as in the client, so they do not cover the entity overlay
PLAYER_MATERIAL = 7
MATERIAL_PALETTE = np.array(
    [
        [0.5, 0.5, 0.5],
        [0.42, 0.55, 0.3],
        [0.3, 0.7, 1.0],
        [0.6, 0.6, 0.6],
        [0.7, 0.7, 0.7],
        [0.8, 0.6, 0.4],
        [1.0, 0.4, 0.4],
        [0.5, 0.5, 0.5],
        [0.3, 0.7, 0.2],
    ],
    dtype=np.float32,
)
BRIGHTNESS = 1.15
SATURATION = 1.8
NEAR_TINT = np.array([1.15, 1.0, 0.85], dtype=np.float32)
FAR_TINT = np.array([0.7, 0.9, 1.25], dtype=np.float32)
BACKGROUND_COLOUR = (8, 10, 14)

# How far (metres) lidar returns must be in front of an entity to hide it (client's rayDepthBias)
ENTITY_DEPTH_BIAS = 1.5
# Rays at or beyond this normalised distance are sky / misses
SKY_THRESHOLD = 0.9
# Points are drawn a touch under 1:1 coverage so they read as discrete returns
POINT_SIZE_FUDGE = 0.9
MAX_POINT_RADIUS_CELLS = 3


def _vector(message, fallback=None) -> np.ndarray | None:
    if message is not None and betterproto.serialized_on_wire(message):
        return np.array([message.x, message.y, message.z], dtype=np.float64)
    return fallback


class Parser:
    """
    Maintains a world space point cloud of lidar returns (a ring buffer, as in the official client)
    and renders it from the latest camera pose.

    Coordinates are Rust / Unity world space: x right, y up, z forward.
    """

    def __init__(
        self,
        width: int,
        height: int,
        near_plane: float = 0.0,
        far_plane: float = 1.0,
        point_buffer_scale: float = 1.0,
    ) -> None:
        self.width = width
        self.height = height
        self.near_plane = near_plane
        self.far_plane = far_plane

        self.scale_factor = 6

        self.point_count = max(1, round(width * height * point_buffer_scale))
        self.point_positions = np.zeros((self.point_count, 3), dtype=np.float64)
        self.point_materials = np.full(self.point_count, -1, dtype=np.int16)
        self.point_shades = np.zeros(self.point_count, dtype=np.float32)
        self.point_sizes = np.zeros(self.point_count, dtype=np.float32)
        # Base RGB (0..1) before shading: palette colour, or the map colour for terrain
        self.point_colours = np.zeros((self.point_count, 3), dtype=np.float32)
        self._ring_index = 0

        self.terrain_map: TerrainMap | None = None

        # Pose of the most recent packet, used as the view when rendering
        self.vertical_fov = 0.0
        self.camera_position = np.zeros(3)
        self.camera_rotation = np.zeros(3)

        # Used by handle_entities to keep a stable set of trees between frames
        self.entities = []
        self.last_fov = 0

        self.lookup_constants = self._generate_lookup_constants(self.width, self.height)
        self._tiled_positions: List[int] | None = None

    def reset_output(self) -> None:
        self.point_materials.fill(-1)
        self._ring_index = 0

    @staticmethod
    def _generate_lookup_constants(width: int, height: int) -> List[int]:
        instance_count = width * height

        sample_position_buffer = [0] * (instance_count * 2)

        buffer_index = 0

        for y in range(height):
            for x in range(width):
                sample_position_buffer[buffer_index] = RNGSource.int32(x)
                buffer_index += 1

                sample_position_buffer[buffer_index] = RNGSource.int32(y)
                buffer_index += 1

        rng = RNGSource(1337)

        for current_position in range(instance_count - 1, 0, -1):
            current_index = 2 * current_position
            random_position = 2 * rng.next_int(current_position + 1)

            current_x = sample_position_buffer[current_index]
            current_y = sample_position_buffer[current_index + 1]

            random_x = sample_position_buffer[random_position]
            random_y = sample_position_buffer[random_position + 1]

            sample_position_buffer[random_position] = current_x
            sample_position_buffer[random_position + 1] = current_y

            sample_position_buffer[current_index] = random_x
            sample_position_buffer[current_index + 1] = random_y

        return sample_position_buffer

    def handle_camera_ray_data(self, data) -> None:
        """Decodes one AppCameraRays packet and adds its returns to the point cloud."""
        if data is None:
            return

        self.vertical_fov = data.vertical_fov
        self.camera_position = _vector(data.camera_position, np.zeros(3))
        sample_rotation = _vector(
            data.sample_rotation, _vector(data.camera_rotation, np.zeros(3))
        )
        self.camera_rotation = _vector(data.camera_rotation, sample_rotation)

        if data.sample_count > 0:
            xs, ys, jxs, jys, rays = self._read_packed(data)
        else:
            xs, ys, jxs, jys, rays = self._read_legacy(data)

        self._add_points(xs, ys, jxs, jys, rays, sample_rotation)

    def _read_packed(self, data):
        if self._tiled_positions is None:
            self._tiled_positions = generate_tiled_positions(self.width, self.height)

        positions = self._tiled_positions
        count = data.sample_count
        distance, alignment, material = decode_packed(
            data.ray_data, count, data.sample_offset, self.width, self.height
        )

        jitter_amount = data.sample_jitter
        seed = data.jitter_seed
        position_index = 2 * data.sample_offset

        xs, ys, jxs, jys, rays = [], [], [], [], []
        for n in range(count):
            while position_index >= len(positions):
                position_index -= len(positions)

            x = positions[position_index]
            y = positions[position_index + 1]
            if x >= 0:
                if jitter_amount:
                    jx, jy = sample_jitter(position_index // 2, seed, jitter_amount)
                else:
                    jx = jy = 0.0
                xs.append(x)
                ys.append(y)
                jxs.append(jx)
                jys.append(jy)
                rays.append((distance[n], alignment[n], material[n]))

            position_index += 2

        return xs, ys, jxs, jys, rays

    def _read_legacy(self, data):
        rays = decode_legacy(data.ray_data)
        lookup = self.lookup_constants
        wrap = len(lookup)
        offset = 2 * data.sample_offset

        xs, ys = [], []
        for _ in rays:
            while offset >= wrap:
                offset -= wrap
            xs.append(lookup[offset])
            ys.append(lookup[offset + 1])
            offset += 2

        zeros = [0.0] * len(rays)
        return xs, ys, zeros, zeros, rays

    def _add_points(self, xs, ys, jxs, jys, rays, sample_rotation) -> None:
        total = len(rays)
        if total == 0:
            return

        start = self._ring_index
        self._ring_index = (start + total) % self.point_count

        # More samples than slots: only the last point_count survive, as in the client
        if total > self.point_count:
            drop = total - self.point_count
            start = (start + drop) % self.point_count
            xs, ys, jxs, jys, rays = (
                xs[drop:],
                ys[drop:],
                jxs[drop:],
                jys[drop:],
                rays[drop:],
            )

        slots = (start + np.arange(len(rays))) % self.point_count
        ray_array = np.asarray(rays, dtype=np.float64)
        distance = ray_array[:, 0] / MAX_DISTANCE
        alignment = ray_array[:, 1] / 63
        material = ray_array[:, 2].astype(np.int64)

        sx = np.asarray(xs, dtype=np.float64) + np.asarray(jxs, dtype=np.float64)
        sy = np.asarray(ys, dtype=np.float64) + np.asarray(jys, dtype=np.float64)

        width, height = self.width, self.height
        world_height = 2 * math.tan(0.5 * radians(self.vertical_fov))

        # Camera space direction through the (jittered) sample, z forward
        px = (sx - width / 2) / width * world_height * (width / height)
        py = (sy - height / 2) / height * world_height
        norm = np.sqrt(px * px + py * py + 1)

        # Radial range along the ray
        radial = distance * self.far_plane - (self.near_plane - 0.05)
        local = np.stack([px, py, np.ones_like(px)], axis=1) * (radial / norm)[:, None]

        rotation = MathUtils.unity_rotation_matrix(sample_rotation)
        world = local @ rotation.T + self.camera_position

        hidden = (distance >= SKY_THRESHOLD) | (material == PLAYER_MATERIAL)
        material = np.where(hidden, -1, np.where(material < 8, material, 0))

        colours = MATERIAL_PALETTE[np.maximum(material, 0)]
        if self.terrain_map is not None:
            terrain = material == TERRAIN_MATERIAL
            if terrain.any():
                colours[terrain] = self.terrain_map.sample(
                    world[terrain, 0], world[terrain, 2]
                )

        self.point_positions[slots] = world
        self.point_materials[slots] = material
        self.point_colours[slots] = colours
        self.point_shades[slots] = 0.5 + 0.5 * alignment
        # World space footprint of one sample at this depth
        self.point_sizes[slots] = radial / norm * (world_height / height)

    def _rasterise(
        self, out_width: int, out_height: int
    ) -> Tuple[np.ndarray, np.ndarray]:
        """
        Projects the point cloud from the current pose.

        Returns an (out_height, out_width, 3) uint8 colour image and an (out_height, out_width)
        depth image (radial distance in metres, inf where nothing was hit).
        """
        colour = np.empty((out_height, out_width, 3), dtype=np.uint8)
        colour[:] = BACKGROUND_COLOUR
        depth = np.full((out_height, out_width), np.inf)

        live = self.point_materials >= 0
        if not live.any() or self.vertical_fov <= 0:
            return colour, depth

        rotation = MathUtils.unity_rotation_matrix(self.camera_rotation)
        local = (self.point_positions[live] - self.camera_position) @ rotation
        colours = self.point_colours[live]
        shades = self.point_shades[live]
        sizes = self.point_sizes[live]

        view_z = local[:, 2]
        in_front = view_z > 0.05
        local, view_z = local[in_front], view_z[in_front]
        colours, shades, sizes = colours[in_front], shades[in_front], sizes[in_front]
        if len(view_z) == 0:
            return colour, depth

        world_height = 2 * math.tan(0.5 * radians(self.vertical_fov))
        aspect = self.width / self.height
        cell = out_height // self.height

        # Screen position, offset by half a cell so a still camera lands on the sample grid
        screen_x = (local[:, 0] / view_z / (world_height * aspect) + 0.5) * out_width
        screen_x += cell / 2
        screen_y = (0.5 - local[:, 1] / view_z / world_height) * out_height
        screen_y -= cell / 2

        radial = np.linalg.norm(local, axis=1)

        # Per point RGB, following the client's fragment shader
        base = colours * shades[:, None]
        luma = base @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
        base = np.clip(luma[:, None] + (base - luma[:, None]) * SATURATION, 0, 1)
        far = self.far_plane if self.far_plane > 0 else 250
        depth_t = np.clip(view_z / far, 0, 1)[:, None]
        base = base * (NEAR_TINT + (FAR_TINT - NEAR_TINT) * depth_t)
        base = base * BRIGHTNESS * (1 - 0.6 * depth_t)
        point_rgb = (np.clip(base, 0, 1) * 255).astype(np.uint8)

        # Splat round discs with a depth test
        point_scale = out_height / world_height * POINT_SIZE_FUDGE
        radius = np.minimum(
            sizes * point_scale / view_z / 2, MAX_POINT_RADIUS_CELLS * cell
        )
        base_x = np.floor(screen_x).astype(np.int64)
        base_y = np.floor(screen_y).astype(np.int64)
        reach = int(math.ceil(radius.max()))

        frag_pixel, frag_depth, frag_point = [], [], []
        indices = np.arange(len(view_z))
        for dy in range(-reach, reach + 1):
            for dx in range(-reach, reach + 1):
                fx = base_x + dx
                fy = base_y + dy
                ox = fx + 0.5 - screen_x
                oy = fy + 0.5 - screen_y
                covered = (ox * ox + oy * oy <= radius * radius) | (dx == 0 and dy == 0)
                covered &= (fx >= 0) & (fx < out_width) & (fy >= 0) & (fy < out_height)
                if not covered.any():
                    continue
                frag_pixel.append(fy[covered] * out_width + fx[covered])
                frag_depth.append(view_z[covered])
                frag_point.append(indices[covered])

        if frag_pixel:
            pixel = np.concatenate(frag_pixel)
            frag_z = np.concatenate(frag_depth)
            point = np.concatenate(frag_point)
            order = np.lexsort((frag_z, pixel))
            pixel, point = pixel[order], point[order]
            nearest = np.ones(len(pixel), dtype=bool)
            nearest[1:] = pixel[1:] != pixel[:-1]
            colour.reshape(-1, 3)[pixel[nearest]] = point_rgb[point[nearest]]

        # Depth for entity occlusion is kept per sample cell (like the client's ray depth map) so
        # the gaps between discs do not let entities behind geometry show through
        cell_x = (screen_x // cell).astype(np.int64)
        cell_y = (screen_y // cell).astype(np.int64)
        on_grid = (
            (cell_x >= 0) & (cell_x < self.width) & (cell_y >= 0) & (cell_y < self.height)
        )
        cell_depth = np.full(self.width * self.height, np.inf)
        np.minimum.at(
            cell_depth,
            cell_y[on_grid] * self.width + cell_x[on_grid],
            radial[on_grid],
        )
        cell_depth = cell_depth.reshape(self.height, self.width)
        depth = np.repeat(np.repeat(cell_depth, cell, axis=0), cell, axis=1)

        return colour, depth

    def handle_entities(
        self,
        image_draw: ImageDraw,
        image_data: Any,
        entities: List[Entity],
        cam_fov: float,
        depth_data: Any,
        far_plane: float,
        width: int,
        height: int,
        entity_render_distance: float,
        max_entity_amount: int,
    ) -> Any:
        image_data = np.array(image_data)

        players = [player for player in entities if player.type == 2]
        trees = [tree for tree in entities if tree.type == 1]

        tree_amount = max_entity_amount - len(players)
        target_trees = []

        if len(trees) < tree_amount:
            target_trees = trees

        else:
            if self.last_fov == cam_fov:
                for entity in self.entities:
                    # Entity is an entity id and we should try and find it in the trees list
                    for tree in trees:
                        if tree.entity_id == entity:
                            target_trees.append(tree)
                            break

            if len(target_trees) < tree_amount:
                random.shuffle(trees)
                target_trees += trees[: tree_amount - len(target_trees)]

        self.entities = [tree.entity_id for tree in target_trees]
        self.last_fov = cam_fov

        entities = players + target_trees
        entities.sort(key=lambda e: e.position.z, reverse=True)

        # position, rotation, size of camera
        cam_pos = np.array([0, 0, 0])
        cam_rot = np.array([0, 0, 0])
        cam_near = 0.01
        cam_far = 1000

        # aspect ratio of the image
        aspect_ratio = width / height

        view_matrix = MathUtils.camera_matrix(cam_pos, cam_rot)
        projection_matrix = MathUtils.perspective_matrix(
            cam_fov, aspect_ratio, cam_near, cam_far
        )

        text = set()

        for entity in entities:
            if entity.position.z > entity_render_distance and entity.type == 1:
                continue

            Parser.handle_entity(
                entity,
                image_draw,
                cam_pos,
                projection_matrix,
                view_matrix,
                image_data,
                depth_data,
                width,
                height,
                cam_near,
                cam_far,
                far_plane,
                cam_fov,
                aspect_ratio,
                text,
            )

        return text, image_data

    @staticmethod
    def handle_entity(
        entity,
        image_draw,
        cam_pos,
        projection_matrix,
        view_matrix,
        image_data,
        depth_data,
        width,
        height,
        cam_near,
        cam_far,
        far_plane,
        cam_fov,
        aspect_ratio,
        text,
    ) -> None:
        entity.size.x = min(entity.size.x, 5)
        entity.size.y = min(entity.size.y, 5)
        entity.size.z = min(entity.size.z, 5)

        entity_pos = np.array(
            [
                entity.position.x,
                entity.position.y + (2 if entity.type == 1 else 0),
                entity.position.z,
                0,
            ]
        )
        entity_rot = np.array(
            [entity.rotation.x, entity.rotation.y, entity.rotation.z, 0]
        )
        entity_size = np.array([entity.size.x, entity.size.y, entity.size.z, 0])

        vertices = (
            MathUtils.get_player_vertices(Vector3(vector3=entity.size))
            if entity.type == 2
            else MathUtils.get_tree_vertices(Vector3(vector3=entity.size))
        )
        # Add the position for the name tag to the vertices
        vertices = np.append(vertices, [np.array([0, 1.3, 0, 1])], axis=0)

        model_matrix = np.matmul(
            np.matmul(
                MathUtils.translation_matrix(entity_pos),
                MathUtils.rotation_matrix(entity_rot),
            ),
            MathUtils.scale_matrix(entity_size),
        )

        # Add rotation to face the camera
        cam_direction = cam_pos - entity_pos[:3]
        cam_direction[1] = 0
        cam_angle = np.arctan2(cam_direction[2], cam_direction[0])
        cam_rotation_matrix = MathUtils.rotation_matrix([0, cam_angle, 0, 0])
        model_matrix = np.matmul(model_matrix, cam_rotation_matrix)

        mvp_matrix = np.matmul(np.matmul(projection_matrix, view_matrix), model_matrix)

        # Calculate the transformed vertices
        transformed_vertices = np.matmul(mvp_matrix, vertices.T).T

        # Normalize the transformed vertices and calculate pixel coordinates
        pixel_coords = tuple(
            map(
                tuple,
                np.round(
                    (
                        (transformed_vertices[:, :2] / transformed_vertices[:, 3, None])
                        * np.array([width, -height])
                        / 2
                    )
                    + np.array([width, height]) / 2
                ).astype(np.int32),
            )
        )

        # Remove the last element of the pixel_coords array
        name_place = pixel_coords[-1]
        pixel_coords = pixel_coords[:-1]

        colour = (
            (PLAYER_COLOUR if not entity.name.isdigit() else SCIENTIST_COLOUR)
            if entity.type == 2
            else MathUtils.get_slightly_random_colour(
                TREE_COLOUR, Vector3(vector3=entity.position)
            )
        )

        MathUtils.set_polygon_with_depth(
            MathUtils.gift_wrap_algorithm(pixel_coords),
            image_data,
            depth_data,
            math.sqrt(
                entity.position.x**2 + entity.position.y**2 + entity.position.z**2
            ),
            colour,
            width,
            height,
            far_plane,
        )

        if entity.type == 2:
            font_size = max(
                MathUtils.get_font_size(
                    entity.position.z, 250, cam_near, cam_far, aspect_ratio, cam_fov
                ),
                1,
            )
            # The font size should be proportional to the size of the entity as it gets further away
            with resources.path(FONT_PATH, "PermanentMarker.ttf") as path:
                font = ImageFont.truetype(str(path), font_size)
            width = image_draw.textlength(entity.name, font=font)
            height = font_size

            name_place1 = (
                name_place[0] - width // 2,
                name_place[1] - height // 2,
            )
            text.add((name_place1, entity.name, font))

    def render(
        self,
        render_entities: bool,
        entities: List[Entity],
        fov: float,
        far_plane: float,
        entity_render_distance: float,
        max_entity_amount: int,
    ) -> Image.Image:
        out_width = self.width * self.scale_factor
        out_height = self.height * self.scale_factor

        colour, depth = self._rasterise(out_width, out_height)

        # The entity renderer works on [x, y] arrays with depth normalised by the far plane
        colour_output = colour.transpose((1, 0, 2)).astype(np.int64)
        depth_output = depth.T / (far_plane if far_plane > 0 else 1)

        image = Image.new("RGBA", (out_width, out_height), (0, 0, 0))
        draw = ImageDraw.Draw(image)

        if not render_entities:
            entities = []

        text, image_data = self.handle_entities(
            draw,
            colour_output,
            entities,
            fov,
            depth_output,
            far_plane,
            image.size[0],
            image.size[1],
            entity_render_distance,
            max_entity_amount,
        )
        image_data = image_data.astype("uint8")

        # transpose the array
        transposed_arr = image_data.transpose((1, 0, 2))

        image = Image.fromarray(transposed_arr, "RGB")

        draw = ImageDraw.Draw(image)
        for pos, name, font in text:
            draw.text(
                pos, name, font=font, fill="white", stroke_width=2, stroke_fill="black"
            )

        return image


class MathUtils:
    VERTEX_CACHE: Dict[Vector3, np.ndarray] = {}
    COLOUR_CACHE: Dict[Tuple[float, float, float, float], Tuple[int, int, int]] = {}

    @staticmethod
    def camera_matrix(position, rotation) -> np.ndarray:
        matrix = np.matmul(
            MathUtils.rotation_matrix(rotation), MathUtils.translation_matrix(-position)
        )
        return np.linalg.inv(matrix)

    @staticmethod
    def unity_rotation_matrix(euler_degrees) -> np.ndarray:
        """
        3x3 rotation for a Unity euler rotation (degrees). Unity applies Z, then X, then Y,
        so the matrix is Ry @ Rx @ Rz. Camera space is x right, y up, z forward.
        """
        pitch, yaw, roll = (radians(float(v)) for v in euler_degrees)
        cx, sx = math.cos(pitch), math.sin(pitch)
        cy, sy = math.cos(yaw), math.sin(yaw)
        cz, sz = math.cos(roll), math.sin(roll)

        rotation_x = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]])
        rotation_y = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]])
        rotation_z = np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]])

        return rotation_y @ rotation_x @ rotation_z

    @staticmethod
    def scale_matrix(size) -> np.ndarray:
        return np.array(
            [[size[0], 0, 0, 0], [0, size[1], 0, 0], [0, 0, size[2], 0], [0, 0, 0, 1]]
        )

    @staticmethod
    def rotation_matrix(rotation) -> np.ndarray:
        pitch = rotation[0]
        yaw = rotation[1]
        roll = rotation[2]

        rotation_x = np.array(
            [
                [1, 0, 0, 0],
                [0, np.cos(pitch), -np.sin(pitch), 0],
                [0, np.sin(pitch), np.cos(pitch), 0],
                [0, 0, 0, 1],
            ]
        )

        rotation_y = np.array(
            [
                [np.cos(yaw), 0, np.sin(yaw), 0],
                [0, 1, 0, 0],
                [-np.sin(yaw), 0, np.cos(yaw), 0],
                [0, 0, 0, 1],
            ]
        )

        rotation_z = np.array(
            [
                [np.cos(roll), -np.sin(roll), 0, 0],
                [np.sin(roll), np.cos(roll), 0, 0],
                [0, 0, 1, 0],
                [0, 0, 0, 1],
            ]
        )

        return np.matmul(np.matmul(rotation_x, rotation_y), rotation_z)

    @staticmethod
    def translation_matrix(position) -> np.ndarray:
        return np.array(
            [
                [1, 0, 0, position[0]],
                [0, 1, 0, position[1]],
                [0, 0, 1, -position[2]],
                [0, 0, 0, 1],
            ]
        )

    @staticmethod
    def perspective_matrix(fov, aspect_ratio, near, far) -> np.ndarray:
        f = 1 / tan(radians(fov) / 2)
        return np.array(
            [
                [f / aspect_ratio, 0, 0, 0],
                [0, f, 0, 0],
                [0, 0, (far + near) / (near - far), 2 * far * near / (near - far)],
                [0, 0, -1, 0],
            ]
        )

    @staticmethod
    def gift_wrap_algorithm(vertices) -> List[Tuple[float, float]]:
        data = np.array(vertices)

        # Check that the min and max are not the same
        if (
            data.max(axis=0)[0] == data.min(axis=0)[0]
            or data.max(axis=0)[1] == data.min(axis=0)[1]
        ):
            return []

        # use convex hull algorithm to find the convex hull from scipy
        hull = ConvexHull(data)
        # get the vertices of the convex hull
        return [tuple(data[i]) for i in hull.vertices]

    @classmethod
    def _convert_colour(
        cls,
        colour: Tuple[float, float, float, float],
    ) -> Tuple[int, int, int]:
        if colour in cls.COLOUR_CACHE:
            return cls.COLOUR_CACHE[colour]

        colour = (
            int(colour[3] * colour[0]),
            int(colour[3] * colour[1]),
            int(colour[3] * colour[2]),
        )

        cls.COLOUR_CACHE[colour] = colour
        return colour

    @staticmethod
    def solve_quadratic(a: float, b: float, c: float, larger: bool) -> float:
        """
        Solves a quadratic equation but only returns either the larger or smaller root depending on the larger parameter
        """
        if a == 0:
            return -c / b

        discriminant = b**2 - 4 * a * c

        if discriminant < 0:
            return 0

        if larger:
            return (-b + math.sqrt(discriminant)) / (2 * a)
        else:
            return (-b - math.sqrt(discriminant)) / (2 * a)

    @classmethod
    def get_tree_vertices(cls, size) -> np.ndarray:
        if size in cls.VERTEX_CACHE:
            return cls.VERTEX_CACHE[size]

        number_of_segments = 14
        segment_angle = (2 * math.pi) / number_of_segments

        vertex_list = []

        for x_value in [size.y / 8, -size.y / 8]:
            for i in range(number_of_segments):
                angle = segment_angle * i

                z = math.sin(angle) * abs(x_value)
                new_x = math.cos(angle) * abs(x_value)

                vertex_list.append([new_x, 0, z, 1])

        vertex_list.append([0, size.y / 2, 0, 1])

        vertices = np.array(vertex_list)
        cls.VERTEX_CACHE[size] = vertices
        return vertices

    @classmethod
    def get_player_vertices(cls, size) -> np.ndarray:
        if size in cls.VERTEX_CACHE:
            return cls.VERTEX_CACHE[size]

        number_of_segments = 14
        segment_angle = (2 * math.pi) / number_of_segments

        vertex_list1 = []
        vertex_list2 = []

        # The vertices of the pill
        height = size.y + 0.3
        width = 0.5 * size.x**size.z
        increment = 0.1

        x = 0
        while x <= width:
            for offset in range(-1, 2, 2):
                x_value = x * offset

                # Use the quadratic formula to find the y values of the top and bottom of the pill
                y1 = MathUtils.solve_quadratic(
                    1, -2 * 0.5, x_value**2 + 0.5**2 - 0.5**2, False
                )
                y2 = MathUtils.solve_quadratic(
                    1,
                    -2 * (height - 0.5),
                    x_value**2 + (height - 0.5) ** 2 - 0.5**2,
                    True,
                )

                if y1 == 0 or y2 == 0:
                    x_value += increment
                    continue

                for i in range(number_of_segments):
                    angle = segment_angle * i

                    z = math.sin(angle) * abs(x_value)
                    new_x = math.cos(angle) * abs(x_value)

                    vertex_list1.append([new_x, y1 / 2, z, 1])
                    vertex_list2.append([new_x, y2 / 2, z, 1])

            # when x is greater than 4/5 of the width, decrease the increment
            if x > 0.8 * width:
                increment = 0.001

            x += increment

        vertices = np.array(vertex_list1 + vertex_list2[::-1])
        cls.VERTEX_CACHE[size] = vertices
        return vertices

    @staticmethod
    def get_slightly_random_colour(colour: str, entity_pos: Vector3) -> str:
        """
        Returns a slightly randomised version of the colour passed in
        Must be the same colour for the same entity id
        """

        r, g, b = int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16)

        # Create an algorithm will slightly vary the colour based on the distance from the origin
        # This is to make it easier to distinguish between entities

        distance_squared = entity_pos.x**2 + entity_pos.y**2 + 2 * entity_pos.z**2

        r += int(distance_squared * 0.0003) % 10
        g += int(distance_squared * 0.0003) % 10
        b += int(distance_squared * 0.0003) % 10

        return f"#{r}{g}{b}"

    @staticmethod
    def get_font_size(distance, font_size, near, far, aspect_ratio, fov) -> int:
        """
        Given the distance from the screen, uses perspective projection matrix to return a font size for some text.

        Args:
        distance (float): Distance from the screen in meters
        text (str): Text to calculate font size for
        font_size (int): Base font size in pixels
        screen_width (int): Width of the screen in pixels
        screen_height (int): Height of the screen in pixels

        Returns:
        int: Font size in pixels
        """
        f = 1.0 / np.tan(np.deg2rad(fov / 2.0))
        projection_matrix = np.array(
            [
                [f / aspect_ratio, 0.0, 0.0, 0.0],
                [0.0, f, 0.0, 0.0],
                [
                    0.0,
                    0.0,
                    (far + near) / (near - far),
                    2.0 * far * near / (near - far),
                ],
                [0.0, 0.0, -1.0, 0.0],
            ]
        )

        # Define the modelview matrix based on the distance from the screen
        modelview_matrix = np.array(
            [
                [1.0, 0.0, 0.0, 0.0],
                [0.0, 1.0, 0.0, 0.0],
                [0.0, 0.0, 1.0, -distance],
                [0.0, 0.0, 0.0, 1.0],
            ]
        )

        # Calculate the projection of the text onto the screen
        text_projection = projection_matrix @ modelview_matrix
        projected_text = np.array([font_size, 0, 0, 1]) @ text_projection
        projected_text /= projected_text[3]
        projected_size = projected_text[0]

        return int(projected_size)

    @staticmethod
    def set_polygon_with_depth(
        vertices, image_data, depth_data, depth, colour, width, height, far_plane
    ) -> None:
        if len(vertices) <= 1:
            return

        colour = MathUtils.convert_colour_to_tuple(colour)

        pixels = MathUtils.get_vertices_in_polygon(vertices, width, height)

        if len(pixels) == 0:
            return

        pixels = pixels[
            (pixels[:, 0] >= 0)
            & (pixels[:, 0] < depth_data.shape[0])
            & (pixels[:, 1] >= 0)
            & (pixels[:, 1] < depth_data.shape[1])
        ]

        # Keep pixels where nothing solid sits more than the bias in front of the entity
        pixels = pixels[
            depth_data[pixels[:, 0], pixels[:, 1]] * far_plane
            > depth - ENTITY_DEPTH_BIAS
        ]

        # Set the pixels to the colour
        image_data[pixels[:, 0], pixels[:, 1]] = colour

    @staticmethod
    def convert_colour_to_tuple(colour) -> Tuple[int, int, int]:
        """
        Converts a colour in the form
        #RRGGBB
        to a tuple of the form
        (R, G, B)
        """
        return int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16)

    @staticmethod
    def get_vertices_in_polygon(vertices, width, height) -> np.ndarray:
        """
        Takes a list of vertices and returns the vertices that are inside the polygon defined by the vertices
        vertices is a list of vertices in the form [x, y]
        width and height specify the size of the bounding box around the polygon
        """
        # Create an image mask for the polygon
        mask = Image.new("L", (width, height), 0)
        ImageDraw.Draw(mask).polygon(vertices, outline=1, fill=1)

        # Convert the mask to a NumPy array
        mask_arr = np.array(mask)

        # Find the indices of the non-zero values in the mask array
        y, x = np.nonzero(mask_arr)

        # Return the vertices that correspond to the non-zero indices
        return np.array(list(zip(x, y)))


class RNGSource:
    def __init__(self, seed):
        self.state = self.int32(seed)
        self.next_state()

    def next_int(self, e):
        t = self.int32((self.next_state() * self.int32(e)) / 4294967295)

        if t < 0:
            t = e + t - 1

        return self.int32(t)

    def next_state(self):
        e = self.state
        t = e

        e = self.int32(e ^ self.int32(e << 13))
        e = self.int32(e ^ (self.uint32(e) >> 17))
        e = self.int32(e ^ self.int32(e << 5))

        self.state = e

        return self.clamp(t)

    @staticmethod
    def clamp(e):
        return e if e >= 0 else 4294967295 + e - 1

    @staticmethod
    def int32(value):
        value = int(value)
        value &= 0xFFFFFFFF

        if value >= 0x80000000:
            value -= 0x100000000

        return value

    @staticmethod
    def uint32(value):
        return value & 0xFFFFFFFF
