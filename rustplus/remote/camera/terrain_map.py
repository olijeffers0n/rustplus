import asyncio
import logging
from io import BytesIO

import numpy as np
import requests
from PIL import Image


class TerrainMap:
    """
    The server's map image, used to colour terrain lidar returns like the official client does.

    World coordinates are centred (-size/2 .. size/2). The image has an ocean margin of
    ``margin`` pixels on every side, and its rows run north to south, matching
    ``worldToMapX`` / ``worldToMapY`` in the client.
    """

    DEFAULT_MARGIN = 500

    def __init__(self, image: Image.Image, world_size: int, margin: int = DEFAULT_MARGIN):
        self.pixels = np.asarray(image.convert("RGB"), dtype=np.float32) / 255
        self.height, self.width = self.pixels.shape[:2]
        self.world_size = world_size
        self.margin = margin

        if world_size <= 0 or min(self.width, self.height) <= 2 * margin:
            raise ValueError(
                f"Map image {self.width}x{self.height} with margin {margin} and world size "
                f"{world_size} leaves no map area"
            )

    def world_to_pixel(self, x: np.ndarray, z: np.ndarray):
        """Continuous image coordinates (column, row from the top) for world x / z."""
        half = self.world_size / 2
        column = (x + half) * ((self.width - 2 * self.margin) / self.world_size) + self.margin
        row = self.height - (
            (z + half) * ((self.height - 2 * self.margin) / self.world_size) + self.margin
        )
        return column, row

    def sample(self, x: np.ndarray, z: np.ndarray) -> np.ndarray:
        """Bilinear, clamp-to-edge lookup of RGB (0..1) at world x / z, like a GL texture read."""
        column, row = self.world_to_pixel(np.asarray(x), np.asarray(z))

        # Texel centres sit at +0.5
        column = np.clip(column - 0.5, 0, self.width - 1)
        row = np.clip(row - 0.5, 0, self.height - 1)

        c0 = np.floor(column).astype(np.int64)
        r0 = np.floor(row).astype(np.int64)
        c1 = np.minimum(c0 + 1, self.width - 1)
        r1 = np.minimum(r0 + 1, self.height - 1)
        fc = (column - c0)[:, None]
        fr = (row - r0)[:, None]

        top = self.pixels[r0, c0] * (1 - fc) + self.pixels[r0, c1] * fc
        bottom = self.pixels[r1, c0] * (1 - fc) + self.pixels[r1, c1] * fc
        return top * (1 - fr) + bottom * fr

    @classmethod
    async def download(
        cls, url: str, world_size: int, margin: int = DEFAULT_MARGIN, timeout: float = 30
    ) -> "TerrainMap":
        def fetch() -> Image.Image:
            response = requests.get(url, timeout=timeout)
            response.raise_for_status()
            image = Image.open(BytesIO(response.content))
            image.load()
            return image

        image = await asyncio.to_thread(fetch)
        return cls(image, world_size, margin)
