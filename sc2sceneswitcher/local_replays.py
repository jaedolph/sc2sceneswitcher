"""Generate post game info by parsing the replay files that SC2 saves locally."""

import glob
import logging
import os
import pathlib
import re
import time
from datetime import timedelta
from typing import Any, Optional

import sc2reader
from sc2reader.engine.plugins import APMTracker, ContextLoader, GameHeartNormalizer
from tabulate import tabulate

from sc2sceneswitcher.config import Config
from sc2sceneswitcher.exceptions import SetupError

LOG = logging.getLogger("sc2sceneswitcher")

# toon handle folders look like "1-S2-1-1234567" (region-S2-realm-profile id)
TOON_HANDLE_REGEX = re.compile(r"^\d+-S2-\d+-\d+$")
REPLAY_GLOB = os.path.join("*", "*", "Replays", "Multiplayer", "*.SC2Replay")
# number of times to try parsing a replay before giving up on it
MAX_PARSE_ATTEMPTS = 10
# the default sc2reader engine does not calculate APM so build one that does
REPLAY_ENGINE = sc2reader.engine.GameEngine(
    plugins=[ContextLoader(), GameHeartNormalizer(), APMTracker()]
)


def find_accounts_folder() -> str:
    """Try to find the "StarCraft II/Accounts" folder that contains the replays.

    If there are multiple Accounts folders (e.g. an old copy of the Documents folder and a wine
    prefix), the one with the most recently saved replay is used.

    :return: path of the Accounts folder, or the standard Windows location if none are found
    """
    home = pathlib.Path.home()
    sc2_accounts = os.path.join("StarCraft II", "Accounts")
    candidates = [
        str(home / "Documents" / sc2_accounts),
        str(home / "OneDrive" / "Documents" / sc2_accounts),
    ]
    # wine/lutris prefixes on linux
    for prefix in [str(home / ".wine"), str(home / "Games" / "*")]:
        candidates += sorted(
            glob.glob(os.path.join(prefix, "drive_c", "users", "*", "Documents", sc2_accounts))
        )

    def newest_replay_mtime(folder: str) -> float:
        mtimes = [os.path.getmtime(path) for path in glob.glob(os.path.join(folder, REPLAY_GLOB))]
        return max(mtimes, default=0.0)

    existing = [candidate for candidate in candidates if os.path.isdir(candidate)]
    if not existing:
        return candidates[0]

    return max(existing, key=newest_replay_mtime)


def load_replay(replay_path: str) -> Any:
    """Load a replay with sc2reader, falling back to skipping the game events (and APM) if they
    can't be parsed, as sc2reader often can't decode game events for new SC2 builds.

    :param replay_path: path to the replay file
    :return: replay object loaded by sc2reader
    """
    try:
        # load_level=4 loads the game events which are needed to calculate APM
        return sc2reader.load_replay(  # pylint: disable=no-member
            replay_path, load_level=4, engine=REPLAY_ENGINE
        )
    except Exception as exp:  # pylint: disable=broad-exception-caught
        LOG.warning(
            "Failed to parse game events of replay %s, APM will show as 0: %s %s",
            replay_path,
            type(exp).__name__,
            exp,
        )
    # load_level=2 loads the players and results only
    return sc2reader.load_replay(  # pylint: disable=no-member
        replay_path, load_level=2, engine=REPLAY_ENGINE
    )


class LocalReplays:
    """Finds and parses the replay of the last game from the local replay folder and writes post
    game stats to file.

    :param config: Config object containing application configuration
    """

    def __init__(self, config: Config) -> None:
        self.accounts_folder = config.sc2_accounts_folder
        self.last_game_file_path = config.last_game_file_path

        self.last_game_start = time.time()
        self.last_replay_found = True
        self.toon_handles: set[str] = set()

        # path and size of a replay seen on the previous poll, used to wait for SC2 to finish
        # writing the replay before parsing it
        self.pending_replay: Optional[tuple[str, int]] = None
        self.parse_attempts = 0

    def setup(self) -> None:
        """Perform initial setup."""
        LOG.info("Configuring local replay parsing...")
        if not os.path.isdir(self.accounts_folder):
            raise SetupError(f'could not find SC2 accounts folder "{self.accounts_folder}"')

        self.toon_handles = self.get_toon_handles()
        if not self.toon_handles:
            raise SetupError(
                f'could not find any SC2 profiles in accounts folder "{self.accounts_folder}"'
            )
        LOG.info("Found SC2 profiles: %s", ", ".join(sorted(self.toon_handles)))

    def get_toon_handles(self) -> set[str]:
        """Get the toon handles (player ids) of the SC2 profiles in the accounts folder. These are
        used to work out which player in a replay is the streamer.

        :return: set of toon handles e.g. {"1-S2-1-1234567"}
        """
        toon_handles = set()
        for account_path in glob.glob(os.path.join(self.accounts_folder, "*", "*")):
            name = os.path.basename(account_path)
            if os.path.isdir(account_path) and TOON_HANDLE_REGEX.match(name):
                toon_handles.add(name)

        return toon_handles

    def find_last_replay(self) -> Optional[str]:
        """Find the replay of the previous game, once SC2 has finished writing it.

        :return: path to the replay file, or None if it is not ready yet
        """
        newest_path = None
        newest_mtime = self.last_game_start
        for path in glob.glob(os.path.join(self.accounts_folder, REPLAY_GLOB)):
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if mtime > newest_mtime:
                newest_path, newest_mtime = path, mtime

        if newest_path is None:
            return None

        # make sure the file has stopped changing size since the previous poll
        size = os.path.getsize(newest_path)
        if self.pending_replay != (newest_path, size):
            LOG.debug("Found replay %s, waiting for it to finish saving", newest_path)
            self.pending_replay = (newest_path, size)
            return None

        return newest_path

    def process_last_replay(self, replay: Any) -> tuple[Optional[bool], str]:
        """Create the post game stats for a replay.

        :param replay: replay object loaded by sc2reader
        :return: tuple containing if the streamer won (None if it could not be determined) and a
            replay info table e.g.
            ***** LAST GAME *****
            Alcyone LE | 0:00:01
            -  -------------  ------  -------  -----
            L  Jaedolph       Terran  4329MMR  700APM
            W  A.I. 1 (Easy)  Zerg    0MMR     83APM
            -  -------------  ------  -------  -----
        """
        message = "***** LAST GAME *****\n"
        message += f"{replay.map_name} | {timedelta(seconds=replay.real_length.seconds)}\n"

        players = []
        streamer_won = None
        for player in replay.players:
            won = player.result == "Win"
            if player.toon_handle in self.toon_handles and player.result in ["Win", "Loss"]:
                streamer_won = won
            players.append(
                [
                    "W" if won else "L",
                    player.name,
                    player.play_race,
                    f"{player.mmr or 0}MMR" if player.is_human else "0MMR",
                    f"{round(getattr(player, 'avg_apm', 0))}APM",
                ]
            )
        message += tabulate(players)
        LOG.debug("Replay info:\n%s", message)

        return streamer_won, message

    def search_for_last_replay(self) -> Optional[bool]:
        """Try to get the last replay.

        :return: True if the streamer won the game, False if they lost, None if the result is not
            known.
        """
        replay_path = self.find_last_replay()
        if replay_path is None:
            LOG.debug("Could not find last replay, it may still be saving")
            return None

        try:
            replay = load_replay(replay_path)
        except Exception as exp:  # pylint: disable=broad-exception-caught
            # sc2reader can raise many different exception types for corrupt or unsupported
            # replays so catch everything here
            self.parse_attempts += 1
            # wait for the file size to be stable again before the next attempt
            self.pending_replay = None
            LOG.error(
                "Failed to parse replay %s (attempt %s of %s): %s %s",
                replay_path,
                self.parse_attempts,
                MAX_PARSE_ATTEMPTS,
                type(exp).__name__,
                exp,
            )
            if self.parse_attempts >= MAX_PARSE_ATTEMPTS:
                LOG.error("Giving up on parsing replay %s", replay_path)
                self.last_replay_found = True
            return None

        streamer_won, replay_info = self.process_last_replay(replay)
        if streamer_won is None:
            LOG.warning(
                "Could not determine the result of the game for profiles %s from replay %s",
                ", ".join(sorted(self.toon_handles)),
                replay_path,
            )

        LOG.info("Writing replay info to %s", self.last_game_file_path)
        self.write_last_game_file(replay_info)

        # mark the last replay as "found" so we stop searching for it
        self.last_replay_found = True
        return streamer_won

    def write_last_game_file(self, text: str) -> None:
        """Write text to the last game file.

        :param text: text to write
        """
        with open(self.last_game_file_path, "w", encoding="utf-8") as file:
            file.write(text)

    def clear_last_replay_info(self) -> None:
        """Reset the "last replay" file and last game start time."""

        self.last_game_start = time.time()
        self.pending_replay = None
        self.parse_attempts = 0
        self.write_last_game_file("")
