"""Ordinary words, of which a value that a probe leaves in an application is made.

The value must look like one of the application's own and be told from
every other of the run: two words of this list and a number. No word names
a fault, a check or a lab.
"""

from __future__ import annotations

import re
from typing import Final

WORDS: Final = tuple(
    re.findall(
        r"[a-z]+",
        """
    acorn almond amber anchor apple apron arrow aspen autumn bacon badge bamboo banjo barley
    barrel basil basket beacon beaver bench berry birch biscuit blanket blossom bonnet bottle
    bramble brass bridge brook broom bucket butter button cabin cactus camel candle canoe canvas
    canyon caramel cargo carpet carrot castle cedar celery chalk cherry chestnut chimney cider
    cinnamon citrus clover cobalt cocoa coconut comet compass copper coral cotton cradle crane
    crayon cricket crimson crystal cushion cypress daisy denim desert dolphin domino donkey dragon
    drum eagle ebony ember emerald falcon feather fennel fern fiddle flannel flute forest fossil
    fountain garden garlic garnet ginger glacier granite grape gravel guitar hammock harbor harvest
    hazel heron hickory honey horizon indigo iris island ivory ivy jacket jasmine jigsaw jungle
    juniper kettle kitten ladder lagoon lantern lavender leather lemon lentil lilac lily linen
    lizard lobster locket lotus magnet magnolia mango maple marble marigold meadow melon meteor
    mint mirror mitten mosaic mulberry muslin mustard napkin nectar needle nickel nutmeg oasis
    oatmeal ocean olive onion opal orange orchard orchid otter oyster paddle panda papaya paper
    parsley pastel peach peanut pear pebble pelican pepper pewter piano picnic pigeon pillow pine
    planet plum pocket pollen poppy potato prairie pretzel pumpkin puzzle quartz quilt rabbit
    radish raisin raven ribbon ridge river robin rocket rosemary ruby saddle saffron salmon
    sandal sapphire satin scarf seashell sesame shadow silver sparrow spinach spruce sugar summer
    sunset swallow teapot thistle thunder thyme timber tomato topaz tulip tunic turnip turtle
    umbrella valley vanilla velvet violet violin walnut walrus willow window winter wisteria
    yarrow yogurt zebra zinnia
        """,
    )
)
