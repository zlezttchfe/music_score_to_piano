import unittest

from PIL import Image

from src.backend.omr.preprocessing import _binarize_otsu, _classify_image


class AudiverisPreprocessingTests(unittest.TestCase):
    def test_clean_monochrome_score_is_classified_as_digital(self):
        image = Image.new("RGB", (100, 100), "white")
        for x in range(100):
            for y in range(10, 20):
                image.putpixel((x, y), (20, 20, 20))
        self.assertEqual(_classify_image(image), "digital")

    def test_colored_photo_is_classified_as_photo(self):
        image = Image.new("RGB", (100, 100), (220, 185, 140))
        self.assertEqual(_classify_image(image), "photo")

    def test_binarization_keeps_dimensions_and_uses_black_white_only(self):
        image = Image.new("L", (3, 1))
        image.putdata([10, 120, 245])
        result = _binarize_otsu(image)
        self.assertEqual(result.size, image.size)
        self.assertLessEqual(set(result.tobytes()), {0, 255})


if __name__ == "__main__":
    unittest.main()
