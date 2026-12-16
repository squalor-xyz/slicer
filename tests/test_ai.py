"""Keep agent onboarding usable before any project state can be trusted."""

from __future__ import annotations

import argparse
import ast
import dataclasses
import io
import json
import re
import shlex
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import support
from slicer import ai, cli, cli_common, config, feedback, ops, relayrun, roles, store, templates


class AiPromptTests(unittest.TestCase):
  def test_AiBuildRoadmap_NamesTheOutlineAndGoalsFilesApart(self) -> None:
    self.assertNotIn("FILE", ai.BUILD_ROADMAP)
    for command in (
      "slicer import OUTLINE --dry-run --json",
      "slicer import OUTLINE --render --json",
      "slicer prose edit goals --file GOALS --render",
    ):
      self.assertIn(command, ai.BUILD_ROADMAP)

  def test_AiSkillHelp_NamesTheJobsItRoutes(self) -> None:
    with redirect_stdout(io.StringIO()) as out:
      with self.assertRaises(SystemExit) as caught:
        cli.main(["ai", "skill", "--help"])
    self.assertEqual(caught.exception.code, 0)
    text = " ".join(out.getvalue().split())
    self.assertNotIn("implement loop", text)
    for job in ("getting started", "building a roadmap", "slice relay"):
      self.assertIn(job, text)

  def test_AiHelpLine_NamesEveryAiSubcommand(self) -> None:
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    aisub = next(a for a in sub.choices["ai"]._actions
                 if isinstance(a, argparse._SubParsersAction))
    help_text = next(a.help for a in sub._choices_actions if a.dest == "ai")
    named = set(help_text.partition(": ")[2].split(", "))
    self.assertEqual(set(aisub.choices) - named, set())

  def _check_text(self, name: str, expected: str) -> None:
    for initialized in (False, True):
      with self.subTest(initialized=initialized), support.TempRepo() as repo, \
           support.isolated_discovery(repo.root):
        if initialized:
          self.assertEqual(repo.run("init")[0], 0)
        self.assertEqual(repo.run("ai", name), (0, expected, ""))

  def test_AiGettingStarted_Text_PrintsTheBuiltInPrompt(self) -> None:
    self._check_text("getting-started", ai.GETTING_STARTED)

  def test_AiBuildRoadmap_Text_PrintsTheBuiltInPrompt(self) -> None:
    self._check_text("build-roadmap", ai.BUILD_ROADMAP)

  def test_AiPrompt_Json_IsNameThenPromptThenCustomized(self) -> None:
    self.assertEqual(ai.PROMPT_NAMES, ("build-roadmap", "getting-started"))
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      for name in ai.PROMPT_NAMES:
        with self.subTest(name=name):
          code, out, err = repo.run("ai", name, "--json")
          self.assertEqual((code, err), (0, ""))
          payload = json.loads(out)
          self.assertEqual(list(payload), ["name", "prompt", "customized"])
          self.assertEqual(payload, {"name": name, "prompt": ai.PROMPTS[name], "customized": False})
          self.assertEqual(ai.prompt_text(name), ai.PROMPTS[name])

  def test_AiPrompt_WritesNothingAndTakesNoLock(self) -> None:
    with support.TempRepo() as repo:
      self.assertEqual(repo.run("init")[0], 0)
      def snapshot():
        return {p.relative_to(repo.root): p.read_bytes() if p.is_file() else None
                for p in repo.root.rglob("*")}
      before = snapshot()
      with patch("slicer.store.project_lock", side_effect=AssertionError("lock")), \
           patch("slicer.cli_ai._ai_project", side_effect=AssertionError("project read")):
        for name in ("build-roadmap", "getting-started"):
          for flags in ((), ("--json",)):
            self.assertEqual(repo.run("ai", name, *flags)[0], 0)
      self.assertEqual(snapshot(), before)

  def test_AiPrompts_PointAtRestAndStayShort(self) -> None:
    for text in (ai.GETTING_STARTED, ai.BUILD_ROADMAP):
      with self.subTest(text=text):
        self.assertIn("slicer ai instructions --rest", text)
        self.assertLessEqual(len(text.splitlines()), 20)
        self.assertLessEqual(len(text), 1400)
        self.assertTrue(text.endswith("\n"))
        self.assertFalse(text.endswith("\n\n"))
        for block in (ai.TRACKING, ai.LOOP, ai.EXITS):
          self.assertNotIn(block, text)

  def test_AiBuildRoadmap_OpensWithTheOwnerSentence(self) -> None:
    self.assertTrue(" ".join(ai.BUILD_ROADMAP.split()).startswith(
      "Review the documentation for this project and use it to build the roadmap "
      "into slicer slices using the slicer CLI."))

  def test_AiPrompts_StopBeforeImplementingOrCommitting(self) -> None:
    text = ai.GETTING_STARTED
    self.assertIn("ask the owner before", text)
    self.assertIn("slicer init", text)
    self.assertIn("Stop there.", text)
    self.assertIn("Do not claim, edit or commit anything until the owner asks.", text)
    text = ai.BUILD_ROADMAP
    self.assertLess(text.index("Stop and show the owner the proposal"),
                    text.index("slicer import OUTLINE --dry-run --json"))
    self.assertIn("Once it is agreed", text)
    self.assertIn("Do not implement, commit or push.", text)


class AiInstructionsTests(unittest.TestCase):
  def test_Instructions_UseOneCallSliceReadPath_AndPreserveReadBeforeStart(self) -> None:
    expected = "slicer next --ready --section \"Implement\" --section \"Check\" --json --lean"
    self.assertIn(expected, ai.LOOP)
    self.assertIn("--section", ai.LOOP)
    self.assertIn("The headings are examples", ai.LOOP)
    self.assertIn("pass the section names the project configures", ai.LOOP)
    self.assertIn("slicer sections", ai.LOOP)
    self.assertIn("Read its scope, dependencies, and acceptance checks", ai.LOOP)
    self.assertIn("before changing its status", ai.LOOP)
    self.assertIn("specification is\n   trusted and needs no clarification", ai.LOOP)
    self.assertLess(ai.LOOP.index("Read its scope"), ai.LOOP.index("slicer start ID"))
    self.assertNotIn("slicer next --json`, then `slicer show", ai.LOOP)

    reference = (Path(__file__).resolve().parents[1] / "docs" / "agents.md")
    docs = reference.read_text(encoding="utf-8")
    self.assertIn(expected, docs)
    prompt = docs.split("### Implement one slice", 1)[1].split("```", 2)[1]
    self.assertIn(expected, prompt)
    self.assertIn("Read the scope, dependencies", prompt)
    self.assertIn("resolve the specification\nwith me first", prompt)
    self.assertLess(prompt.index("Read the scope"), prompt.index("slicer start ID"))
    self.assertIn("Once the specification is clear and trusted", prompt)

    reference_flow = docs.split("**`slicer next` is the queue.**", 1)[1].split(
      "**Read only the implementation sections.**", 1
    )[0]
    self.assertLess(reference_flow.index("resolve any\nambiguity"),
                    reference_flow.index("slicer start ID"))
    self.assertIn("If the\nspecification is already trusted", reference_flow)

  def test_ImplementPrompt_FollowsThePrintedFinish(self) -> None:
    docs = (Path(__file__).resolve().parents[1] / "docs" / "agents.md").read_text(encoding="utf-8")
    prompt = docs.split("### Implement one slice", 1)[1].split("```", 2)[1]
    for text in ("slicer ai instructions", "implement_finish", "slicer done ID", "slicer handoff ID"):
      self.assertIn(text, prompt)
    self.assertIn("run done only after review and merge", prompt)
    self.assertEqual(prompt.count("run done only after review and merge"), 1)
    self.assertGreater(
      prompt.index("run done only after review and merge"), prompt.index("slicer handoff ID")
    )
    self.assertLess(prompt.index("slicer done ID"), prompt.index("slicer handoff ID"))
    self.assertNotIn("--check", prompt)
    self.assertLess(prompt.index("Read the scope"), prompt.index("slicer start ID"))
    self.assertIn("resolve the specification\nwith me first", prompt)
    self.assertIn("Do not commit or\npublish unless separately authorized", prompt)

  def test_PickupParagraph_NamesTheDefaultFinishAndTheHandoffChoice(self) -> None:
    docs = (Path(__file__).resolve().parents[1] / "docs" / "agents.md").read_text(encoding="utf-8")
    pickup = docs.split("**`slicer next` is the queue.**", 1)[1].split(
      "**Read only the implementation sections.**", 1
    )[0]
    self.assertIn('`slicer done ID --note "..." --render` followed by `slicer check`', pickup)
    self.assertIn("the\ndefault finish", pickup)
    self.assertIn("`implement_finish` is `handoff`", pickup)
    self.assertIn("handoff command from\n`slicer ai instructions`", pickup)

  def test_GettingStarted_LabelsBothFinishesAndRendersTheLoopExamples(self) -> None:
    guide = (Path(__file__).resolve().parents[1] / "docs" / "getting-started.md").read_text(
      encoding="utf-8"
    )
    sections = (
      ("## Start the work", "$ slicer start S01 --render", "S01 -> started"),
      ("## Finish and verify", "default finish, `done`",
       'slicer done S01 --note "Greeting checked" --render', "S01 -> done", "slicer check"),
      ("### Handoff alternative", "When `implement_finish` is `handoff`",
       "$ slicer handoff S01 --render", "S01 -> review, unclaimed", "slicer config implement_finish"),
    )
    for heading, *examples in sections:
      section = guide.partition(heading + "\n")[2].split("\n## ", 1)[0]
      for example in examples:
        with self.subTest(heading=heading, example=example):
          self.assertIn(example, section)

  def test_GettingStarted_MovedSections_KeepOldAnchorSignposts(self) -> None:
    guide = (Path(__file__).resolve().parents[1] / "docs" / "getting-started.md").read_text(
      encoding="utf-8"
    )
    anchors = (
      "1-install",
      "install-it-no-clone",
      "develop-on-it-clone--editable",
      "2-set-it-up",
      "3-configure-before-you-add-anything",
      "worked-workflows",
      "a-new-project-goals-to-a-roadmap",
      "an-existing-project-ai-review-to-a-roadmap",
      "import-prioritize-and-work-through-either-example",
      "4-get-your-roadmap-in",
      "4a-from-nothing",
      "4b-in-bulk-from-a-markdown-outline",
      "4c-from-an-existing-legacy-markdown-tree",
      "5-turn-an-item-into-a-slice",
      "6-the-loop",
      "priority",
      "relay-roles",
      "batch-changes",
      "7-passes-if-you-want-them",
      "goals-and-non-goals",
      "8-wire-it-into-ci",
      "9-when-something-goes-wrong",
    )
    for anchor in anchors:
      with self.subTest(anchor=anchor):
        pattern = rf'<a id="{anchor}"></a> \[[^\]]+\]\(([^\)]+)\)'
        self.assertRegex(guide, pattern)
        target, _, fragment = re.search(pattern, guide).group(1).partition("#")
        path = Path(__file__).resolve().parents[1] / "docs" / target
        self.assertTrue(path.is_file(), f"Missing signpost target: {target}")
        if fragment:
          text = path.read_text(encoding="utf-8")
          ids = set(re.findall(r'<a id="([^"]+)"', text))
          counts = {}
          for heading in re.findall(r"^#{1,6} +(.+?) *#* *$", text, re.MULTILINE):
            heading = re.sub(r"<[^>]+>", "", heading).lower()
            slug = re.sub(r"[^\w\- ]", "", heading).replace(" ", "-")
            count = counts.get(slug, 0)
            counts[slug] = count + 1
            ids.add(f"{slug}-{count}" if count else slug)
          self.assertIn(fragment, ids, f"Missing signpost fragment: {target}#{fragment}")

  def test_Instructions_ExplainBlockedMarker_InListRows(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      text = repo.run("ai", "instructions")[1]
    expected = (
      "The text form of `list` and `find` marks an item that waits on a dependency "
      "not yet met with `!` after the row number; `slicer show ID --json --lean` "
      "names its `depends_on`."
    )
    for output, body in (("instructions", text), ("skill", ai.skill_text())):
      with self.subTest(output=output):
        self.assertIn(expected, body)

  def test_Tracking_RequiresTheCliForReadsAndEdits_InInstructionsAndSkill(self) -> None:
    self.assertIn(ai.TRACKING, ai.INSTRUCTIONS)
    self.assertIn(ai.TRACKING, ai.skill_text())
    text = ai.TRACKING
    self.assertIn("read and to change", text)
    for noun in ("goals", "items", "slices", "notes", "history", "roadmap prose"):
      self.assertIn(noun, text)
    self.assertIn("reviewing a roadmap", text)
    self.assertIn("planning work", text)
    for verb in ("open", "search", "parse", "edit"):
      self.assertIn(verb, text)
    self.assertIn("tracking JSON", text)
    self.assertIn("history file", text)
    self.assertIn("generated roadmap and slice output", text)
    for command in (
      "slicer goals --json",
      "slicer list --json",
      "slicer status --json",
      "slicer stats --json",
      "slicer show ID --json",
      "slicer next --ready --json",
      "slicer find topic --json",
      "slicer prose list --json",
      "slicer prose show goals --json",
      "slicer log --json",
      "slicer check --json",
    ):
      self.assertIn(command, text)
    for command in (
      "goals", "list", "status", "stats", "show ID", "next --ready", "find topic",
      "prose list", "prose show goals", "log",
    ):
      self.assertIn(f"slicer {command} --json --lean", text)
    self.assertNotIn("slicer check --json --lean", text)
    self.assertIn("Use --lean on reads", text)
    self.assertIn("propose a roadmap item", text)
    self.assertIn("Do not switch to the tracking files.", text)
    self.assertIn("Source code", text)
    self.assertIn("ordinary project documentation", text)
    self.assertIn("templates", text)
    self.assertIn("this skill", text)
    self.assertIn("explicitly asks you to inspect or", text)
    self.assertIn("repair tracking internals", text)
    self.assertIn("PYTHONPATH=src python3 -m slicer", text)
    self.assertNotIn("slicer handoff ID --render --json", text)
    self.assertNotIn("only after review and merge are complete", text)
    self.assertNotIn(".slicer/render/", text)
    handoff = ai.skill_text("handoff")
    self.assertIn("slicer handoff ID --render --json", handoff)
    self.assertIn("ready for review", handoff)
    self.assertIn("only after review and merge are complete", handoff)
    skill = ai.skill_text()
    self.assertIn("review a roadmap", skill)
    self.assertIn("plan work", skill)
    agents = (Path(__file__).resolve().parents[1] / "AGENTS.md").read_text(encoding="utf-8")
    self.assertIn("Read and change tracking state through the slicer CLI.", agents)
    reference = (Path(__file__).resolve().parents[1] / "docs" / "agents.md").read_text(encoding="utf-8")
    review = reference.split("### Review an existing project", 1)[1].split("```", 2)[1]
    self.assertIn("slicer goals", review)
    self.assertNotIn("existing roadmap", review)

  def test_Instructions_SayNextOffersOnlyOpenAndStartedWork(self) -> None:
    text = ai.INSTRUCTIONS
    start = text.index("Do not combine `--ready` and `--show`.")
    window = text[start:start + 600]
    self.assertIn("config.statuses", window)
    self.assertIn("custom status", window)
    self.assertIn("open work", window)
    self.assertIn("started work", window)
    self.assertIn("`draft`", window)
    self.assertIn("`blocked`", window)
    self.assertIn("hold_flags", window)
    self.assertIn("reviewing", window)

  def test_Instructions_NamePerCallOwnerForSharedCheckouts(self) -> None:
    text = ai.INSTRUCTIONS
    self.assertIn("--owner NAME", text)
    self.assertIn("SLICER_CLAIM_OWNER", text)
    self.assertIn("slicer log --by NAME", text)

  def test_Instructions_LeaveRenderUnread_AndDoNotLinkTheLongReference(self) -> None:
    text = ai.INSTRUCTIONS
    self.assertNotIn("docs/agents.md", text)
    self.assertIn("Do not open or hand-merge `.slicer/render/`", text)
    self.assertIn("run `slicer render` then `slicer check`", text)
    self.assertIn("Do not invent the section body.", text)
    self.assertIn("unspecified", text)
    self.assertIn("--render --strict", text)
    self.assertNotIn("--require-render", text)
    agents = (Path(__file__).resolve().parents[1] / "docs" / "agents.md").read_text(encoding="utf-8")
    self.assertLess(len(ai.skill_text()), len(agents) // 2)

  def test_Instructions_OutsideProject_TextAndJsonHaveIdenticalContent(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, text, err = repo.run("ai", "instructions")
      self.assertEqual(code, 0)
      self.assertIn("printing the generic guide", err)
      code, out, err = repo.run("ai", "instructions", "--json")
      self.assertEqual(code, 0)
      self.assertIn("printing the generic guide", err)
      self.assertEqual(json.loads(out), {"instructions": text})
      self.assertEqual(text, ai.INSTRUCTIONS)
      self.assertTrue(text.startswith(ai.TRACKING_RULE + "\n"))
      self.assertLess(text.index(ai.TRACKING_RULE), text.index(ai.LOOP))
      self.assertEqual(list(repo.root.iterdir()), [])

  def test_Instructions_ReadsConfigAndIndex_WithoutLockingOrWriting(self) -> None:
    with support.TempRepo() as repo:
      self.assertEqual(repo.run("init")[0], 0)
      data = json.loads((repo.root / ".slicer/config.json").read_text())
      data["implement_finish"] = "handoff"
      (repo.root / ".slicer/config.json").write_text(json.dumps(data) + "\n")
      before = {p.relative_to(repo.root): p.read_bytes()
                for p in repo.root.rglob("*") if p.is_file()}
      with patch("slicer.store.project_lock", side_effect=AssertionError("lock")), \
           patch("slicer.store.load", side_effect=AssertionError("load")):
        code, text, err = repo.run("ai", "instructions")
      self.assertEqual((code, err), (0, ""))
      self.assertIn("slicer handoff ID --render --json", text)
      self.assertNotIn("slicer done", text.split("## Hand off for review", 1)[0].split("4. Run", 1)[1])
      after = {p.relative_to(repo.root): p.read_bytes()
               for p in repo.root.rglob("*") if p.is_file()}
      self.assertEqual(after, before)

  def test_Instructions_UnreadableIndex_WarnsAndStaysGeneric(self) -> None:
    with support.TempRepo() as repo:
      self.assertEqual(repo.run("init")[0], 0)
      repo.write(".slicer/index.json", "{")
      before = {p.relative_to(repo.root): p.read_bytes()
                for p in repo.root.rglob("*") if p.is_file()}
      code, text, err = repo.run("ai", "instructions")
      self.assertEqual(code, 0)
      self.assertEqual(text, ai.INSTRUCTIONS)
      self.assertIn("printing the generic guide", err)
      after = {p.relative_to(repo.root): p.read_bytes()
               for p in repo.root.rglob("*") if p.is_file()}
      self.assertEqual(after, before)

  def test_Instructions_ValidAndCorruptState_LeaveAllFilesUnchanged(self) -> None:
    with support.TempRepo() as repo:
      self.assertEqual(repo.run("init")[0], 0)
      for corrupt in (False, True):
        if corrupt:
          repo.write(".slicer/config.json", "not JSON")
          repo.write(".slicer/index.json", "also not JSON")
        before = {p.relative_to(repo.root): p.read_bytes()
                  for p in repo.root.rglob("*") if p.is_file()}
        for flags in ((), ("--json",)):
          with self.subTest(corrupt=corrupt, flags=flags):
            code, text, err = repo.run("ai", "instructions", *flags)
            self.assertEqual(code, 0)
            body = json.loads(text)["instructions"] if flags else text
            self.assertEqual(body, ai.INSTRUCTIONS)
            if corrupt:
              self.assertIn("printing the generic guide", err)
            else:
              self.assertEqual(err, "")
        after = {p.relative_to(repo.root): p.read_bytes()
                 for p in repo.root.rglob("*") if p.is_file()}
        self.assertEqual(after, before)

  def test_Instructions_HelpAtEveryLevel_IsDiscoverableAndHumanReadable(self) -> None:
    for argv, expected in (
      (("--help",), "agent onboarding: instructions, skill, relay"),
      (("ai", "--help"), "instructions"),
      (("ai", "--help"), "skill"),
      (("ai", "instructions", "--json", "--help"), "warns on stderr"),
    ):
      with self.subTest(argv=argv), redirect_stdout(io.StringIO()) as out, \
           redirect_stderr(io.StringIO()) as err:
        with self.assertRaises(SystemExit) as caught:
          cli.main(list(argv))
        self.assertEqual(caught.exception.code, 0)
        self.assertIn(expected, " ".join(out.getvalue().split()))
        self.assertTrue(out.getvalue().startswith("usage: slicer"))
        self.assertEqual(err.getvalue(), "")

  def test_Instructions_InvalidSyntax_ReturnsAiUsageEnvelope(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      for argv in (
        ("ai", "unknown", "--json"),
        ("ai", "instructions", "--unknown", "--json"),
        ("ai", "instructions", "--render", "--json"),
      ):
        with self.subTest(argv=argv):
          code, out, err = repo.run(*argv)
          self.assertEqual(code, 2)
          error = json.loads(out)["error"]
          self.assertEqual(error["code"], "usage")
          self.assertEqual(error["command"], "ai")
          self.assertIn("usage: slicer", err)

  def test_Ai_BareCommand_MatchesInstructions_IncludingJsonBeforeTheSubcommand(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      for flags in ((), ("--json",), ("--json", "--lean")):
        with self.subTest(flags=flags):
          bare = repo.run("ai", *flags)
          named = repo.run("ai", "instructions", *flags)
          self.assertEqual(bare[0], 0)
          self.assertEqual(bare, named)
      before = repo.run("ai", "--json", "instructions")
      after = repo.run("ai", "instructions", "--json")
      self.assertEqual(before[0], 0)
      self.assertEqual(before, after)
      skill = repo.run("ai", "skill", "--json")
      skill_first = repo.run("ai", "--json", "skill")
      self.assertEqual(skill[0], 0)
      self.assertEqual(skill_first, skill)
      self.assertNotEqual(skill[1], repo.run("ai", "--json")[1])

  def test_Skill_Description_NamesGettingStartedAndBuildingARoadmap(self) -> None:
    for job in ("get started", "build a roadmap", "review a roadmap", "plan work"):
      with self.subTest(job=job):
        self.assertIn(job, ai.SKILL_DESCRIPTION)

  def test_Skill_Jobs_RouteEachJobToItsCommand(self) -> None:
    text = ai.skill_text()
    self.assertIn(ai.SKILL_JOBS, text)
    self.assertLess(text.index(ai.TRACKING_RULE), text.index(ai.SKILL_JOBS))
    self.assertLess(text.index(ai.SKILL_JOBS), text.index(ai.LOOP))
    for command in (
      "slicer ai getting-started", "slicer ai build-roadmap",
      "slicer ai instructions --rest", "slicer ai relay",
    ):
      with self.subTest(command=command):
        self.assertIn(command, ai.SKILL_JOBS)
    self.assertIn("Implementing a slice: follow the steps below.", ai.SKILL_JOBS)

  def test_Skill_Jobs_InEveryFinishMode(self) -> None:
    for finish, kind in (("handoff", ""), ("done", "report")):
      with self.subTest(finish=finish, kind=kind):
        self.assertIn(ai.SKILL_JOBS, ai.skill_text(finish, kind))

  def test_Skill_MatchesTheInstructionsLoop_AndTheCommittedFile(self) -> None:
    text = ai.skill_text()
    self.assertIn(ai.LOOP, text)
    self.assertIn(ai.EXITS, text)
    self.assertIn(ai.LOOP, ai.INSTRUCTIONS)
    self.assertIn(ai.EXITS, ai.INSTRUCTIONS)
    for command in (
      "slicer next --ready --section \"Implement\" --section \"Check\" --json --lean",
      "slicer start ID --render --strict --json",
      "slicer edit ID --section NAME --text \"Body\" --render --strict --json",
      "slicer check --json",
      "slicer done ID --note \"Describe the verified outcome\" --render --check --json",
    ):
      self.assertIn(command, text)
    self.assertNotIn("--require-render", text)
    self.assertNotIn("docs/agents.md", text)
    self.assertNotIn(".slicer/render/", text)
    for code in ("Exit 0", "exit 1", "exit 2", "exit 3"):
      self.assertIn(code, text)
    self.assertNotIn("import --skeleton", text)
    path = Path(__file__).resolve().parents[1] / "skills" / "slicer" / "SKILL.md"
    self.assertEqual(path.read_text(encoding="utf-8"), text)

  def test_CommittedSkill_MatchesSkillText(self) -> None:
    root = Path(__file__).resolve().parents[1]
    text = ai.skill_text()
    for rel in (
      "skills/slicer/SKILL.md",
      ".claude/skills/slicer/SKILL.md",
      ".agents/skills/slicer/SKILL.md",
    ):
      with self.subTest(path=rel):
        committed = (root / rel).read_text(encoding="utf-8")
        self.assertEqual(committed, text)
        self.assertIn(
          "When the owner asks for a slice relay, run `slicer ai relay` and confirm its "
          "Setup with the owner before creating the worktree.",
          committed,
        )

  def test_Skill_OutsideProject_TextAndJsonMatch(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, text, err = repo.run("ai", "skill")
      self.assertEqual(code, 0)
      self.assertIn("printing the generic guide", err)
      self.assertEqual(text, ai.skill_text())
      self.assertTrue(text.split("---\n", 2)[2].lstrip().startswith(ai.TRACKING_RULE + "\n"))
      code, out, err = repo.run("ai", "skill", "--json")
      self.assertEqual(code, 0)
      self.assertIn("printing the generic guide", err)
      self.assertEqual(json.loads(out), {"skill": text})
      self.assertEqual(list(repo.root.iterdir()), [])

  def test_FinishText_FollowsImplementFinish_InSkillAndInstructions(self) -> None:
    done_skill = ai.skill_text("done")
    done_guide = ai.instructions_text("done")
    done_command = (
      'slicer done ID --note "Describe the verified outcome" --render --check --json'
    )
    for text in (done_skill, done_guide):
      self.assertIn("Step 4 is the finish.", text)
      self.assertNotIn("only after review and merge are complete", text)
      self.assertIn(done_command, text)
      self.assertIn("slicer handoff ID --render --check --json", text)

    handoff_skill = ai.skill_text("handoff")
    self.assertIn("slicer handoff ID --render --json", handoff_skill)
    self.assertIn("only after review and merge are complete", handoff_skill)
    self.assertNotIn("slicer done", handoff_skill)
    step = handoff_skill.split("4. Run", 1)[1].split("If `next` JSON", 1)[0]
    self.assertIn("slicer handoff ID --render --check --json", step)

    done_section = done_guide.split("## Hand off for review", 1)[1].split("\n## ", 1)[0]
    self.assertIn(ai.HANDOFF_APPLIES, done_section)
    self.assertIn("When step 4 is done, that command is the finish.", done_section)

    handoff_guide = ai.instructions_text("handoff")
    handoff_section = handoff_guide.split("## Hand off for review", 1)[1].split("\n## ", 1)[0]
    self.assertIn(ai.HANDOFF_REVIEW_SENTENCE, handoff_section)

    rest = ai.rest_text()
    self.assertIn("## Hand off for review", rest)
    self.assertIn(ai.HANDOFF_APPLIES, rest)
    self.assertNotIn(ai.DONE_CLOSER, rest)
    self.assertNotIn(ai.HANDOFF_REVIEW_SENTENCE, rest)
    with support.TempRepo() as repo:
      self.assertEqual(repo.run("init")[0], 0)
      data = json.loads((repo.root / ".slicer/config.json").read_text())
      data["implement_finish"] = "handoff"
      (repo.root / ".slicer/config.json").write_text(json.dumps(data) + "\n")
      code, text, err = repo.run("ai", "instructions", "--rest")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(text, rest)

  def test_Skill_HandoffProject_DropsTheDoneCommand_AndKeepsTheReviewStep(self) -> None:
    with support.TempRepo() as repo:
      self.assertEqual(repo.run("init")[0], 0)
      data = json.loads((repo.root / ".slicer/config.json").read_text())
      del data["implement_finish"]
      (repo.root / ".slicer/config.json").write_text(json.dumps(data) + "\n")
      code, text, err = repo.run("ai", "skill")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(text, ai.skill_text())
      self.assertIn("slicer done ID", text)
      data["implement_finish"] = "handoff"
      (repo.root / ".slicer/config.json").write_text(json.dumps(data) + "\n")
      code, text, err = repo.run("ai", "skill")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(text, ai.skill_text("handoff"))
      step = text.split("4. Run", 1)[1].split("If `next` JSON", 1)[0]
      self.assertIn("slicer handoff ID --render --check --json", step)
      self.assertNotIn("done", step)
      self.assertNotIn("slicer done", text)
      self.assertIn("only after review and merge are complete", text)

  def test_Ai_RequiredReport_ExposesKindAndCurrentAttemptInstructions(self) -> None:
    with support.TempRepo() as repo:
      repo.run("init")
      path = repo.root / ".slicer/config.json"
      data = json.loads(path.read_text())
      data["handoff_requires_note_kind"] = "implementation report"
      path.write_text(json.dumps(data))
      before = {p: p.read_bytes() for p in (repo.root / ".slicer").rglob("*") if p.is_file()}
      for finish in ("done", "handoff"):
        data["implement_finish"] = finish
        path.write_text(json.dumps(data))
        before[path] = path.read_bytes()
        for command in ("instructions", "skill"):
          code, out, err = repo.run("ai", command, "--json")
          self.assertEqual((code, err), (0, ""))
          text = json.loads(out)[command]
          self.assertIn("handoff_requires_note_kind to 'implementation report'", text)
          self.assertIn("slicer note ID --kind 'implementation report' --text", text)
          self.assertIn("current implementation attempt", text)
          self.assertIn("Changing attempts manually", text)
          if finish == "handoff" and command == "skill":
            self.assertNotIn("slicer done", text)
        self.assertEqual({p: p.read_bytes() for p in (repo.root / ".slicer").rglob("*") if p.is_file()}, before)
      self.assertEqual(repo.run("ai", "instructions", "--rest")[1], ai.rest_text())

  def test_Instructions_TargetedRead_DocumentsRepeatedSectionAndContext(self) -> None:
    text = ai.INSTRUCTIONS
    example = 'slicer show ID --section "Implement" --section "Check" --context --json'
    self.assertIn(example, text)
    self.assertGreaterEqual(example.count("--section"), 2)
    self.assertIn("--context", example)
    start = text.index(example)
    window = text[max(0, start - 240): start + len(example) + 240]
    self.assertIn("examples", window)
    self.assertIn("the project configures", window)
    self.assertNotIn("every project", window.lower())
    self.assertNotIn("all projects", window.lower())

  def test_Instructions_CommandExamples_AreAcceptedByTheParser(self) -> None:
    commands = re.findall(r"`(slicer [^`]+)`", ai.INSTRUCTIONS + ai.skill_text()
                           + ai.GETTING_STARTED + ai.BUILD_ROADMAP)
    self.assertTrue(commands)
    parser = cli.build_parser()
    for command in commands:
      with self.subTest(command=command):
        parser.parse_args(shlex.split(command)[1:])

  def test_Instructions_Rest_LeavesOutEverySkillBlock(self) -> None:
    text = ai.rest_text()
    for block in (ai.TRACKING_RULE, ai.TRACKING, ai.SKILL_JOBS, ai.LOOP,
                  ai.SPEC_GAP, ai.EXITS, ai.HANDOFF_STEP):
      self.assertNotIn(block, text)
    for heading in (
      "## Read the project first",
      "## Plan and record agreed work",
      "## Hand off for review",
      "## State and command results",
    ):
      self.assertIn(heading, text)
    self.assertIn("Do not combine `--ready` and `--show`.", text)

  def test_Instructions_Rest_StaysUnderItsShareOfTheFullText(self) -> None:
    # A size budget: the rest text stays under 61% of the full guide. It was 60% until
    # s493 grew the Local feedback section, which both texts carry (owner, 2026-12-03).
    self.assertLess(len(ai.rest_text()), len(ai.INSTRUCTIONS) * 0.61)

  def test_Instructions_Full_IsUnchangedByTheSplit(self) -> None:
    expected = (
      f"{ai.TRACKING_RULE}\n\n"
      + ai.INTRO + ai.PLAN + ai.TRACKING + "\n"
      + "## Implement one slice\n\n" + ai.LOOP + ai.SPEC_GAP + "\n" + ai.IMPLEMENT_MORE
      + ai.HANDOFF_SECTION + ai.BETWEEN_SLICES + ai.STATE + ai.FEEDBACK + ai.EXITS
      + "\n" + ai.DONE_CLOSER
    )
    self.assertEqual(ai.INSTRUCTIONS, expected)
    self.assertIn(ai.loop_text("handoff"), ai.instructions_text("handoff"))

  def test_Instructions_Feedback_InTheGuideAndRestButNotTheSkill(self) -> None:
    self.assertIn("slicer feedback-report --dry-run", ai.FEEDBACK)
    self.assertIn("only when the owner\nasks", ai.FEEDBACK)
    self.assertIn(ai.FEEDBACK, ai.INSTRUCTIONS)
    self.assertIn(ai.FEEDBACK.rstrip("\n"), ai.rest_text())
    self.assertNotIn("feedback-report", ai.skill_text())
    self.assertIn("slicer issues-pull", ai.FEEDBACK)
    self.assertIn("pull only when the owner\nasks", ai.FEEDBACK)
    self.assertNotIn("issues-pull", ai.skill_text())

  def test_Instructions_Feedback_NameTheSharedEntryAndKeepTheContract(self) -> None:
    flat = " ".join(ai.FEEDBACK.split())
    for phrase in ("--proposal", "--evidence", "--tool", "--by", "`deterministic-check`",
                   "The same tool, kind and proposal is stored once.", "`ork ai feedback`"):
      self.assertIn(phrase, flat)
    self.assertEqual(ai.RELAY_CONTRACT, 13)
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      for argv in (("relay",), ("relay-orchestrator",), ("relay-orchestrator", "--session")):
        with self.subTest(argv=argv):
          code, text, err = repo.run("ai", *argv)
          self.assertEqual(code, 0, err)
          self.assertNotIn("--proposal", text)
          self.assertNotIn(flat, " ".join(text.split()))

  def test_FeedbackEntryKinds_MatchRelayToolFeedbackKinds(self) -> None:
    self.assertEqual(feedback.ENTRY_KINDS, ai.RELAY_TOOL_FEEDBACK_KINDS)

  def test_Instructions_RestFlag_TextAndJson(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, text, err = repo.run("ai", "instructions", "--rest")
      self.assertEqual(code, 0)
      self.assertEqual(err, "")
      self.assertEqual(text, ai.rest_text())
      code, out, _err = repo.run("ai", "instructions", "--rest", "--json")
      self.assertEqual(code, 0)
      self.assertEqual(json.loads(out), {"instructions": text})
      for argv in (("ai", "--rest"), ("ai", "--rest", "instructions")):
        with self.subTest(argv=argv):
          code, again, _err = repo.run(*argv)
          self.assertEqual(code, 0)
          self.assertEqual(again, text)

  def test_Skill_LastLine_PointsAtRest(self) -> None:
    last = [line for line in ai.skill_text().splitlines() if line.strip()][-1]
    self.assertEqual(
      last,
      "For planning, filing, claims, and review, run `slicer ai instructions --rest`; "
      "it leaves out what this skill already says.",
    )

  def test_AgentsGuide_Onboarding_DoesNotRequireTheLongDocs(self) -> None:
    text = (Path(__file__).resolve().parents[1] / "AGENTS.md").read_text(encoding="utf-8")
    opening = " ".join(text.split("## Install", 1)[0].split())
    roadmap = text.split("## Working on the roadmap", 1)[1].split("## House style", 1)[0]
    self.assertNotIn("before changing anything non-trivial", opening)
    self.assertNotIn("Read README.md", roadmap)
    self.assertIn("one command", roadmap)
    self.assertIn("docs/agents.md", roadmap)

  def test_AgentsGuide_UsesTheBoundedPickup_NotNextThenShow(self) -> None:
    text = (Path(__file__).resolve().parents[1] / "AGENTS.md").read_text(encoding="utf-8")
    section = text.split("## Working on the roadmap", 1)[1].split("## House style", 1)[0]
    pickup = section.split("To pick up existing work", 1)[1].split("```", 2)[1]
    self.assertIn(
      'slicer next --ready --section "Implement" --section "Check" --json --lean',
      pickup,
    )
    self.assertGreaterEqual(pickup.count("--section"), 2)
    self.assertNotIn("slicer show", pickup)
    self.assertIn("slicer start <ID> --render --strict", section)
    self.assertIn("slicer edit S07 --section Why --file note.md --render --strict", section)
    # s235: the landing `done` moved to docs/landing.md; s327: `land` took its place.
    landing = (Path(__file__).resolve().parents[1] / "docs" / "landing.md").read_text(encoding="utf-8")
    land = 'slicer land <ID> --branch feature/<id>-<slug> --note "Describe the verified outcome"'
    self.assertIn(land, landing)
    self.assertNotIn(land + " --strict", landing)

  def test_AgentsGuide_NamesSuiteDurationAndBackgroundRun(self) -> None:
    text = (Path(__file__).resolve().parents[1] / "AGENTS.md").read_text(encoding="utf-8")
    section = text.split("## Commands", 1)[1].split("\n## ", 1)[0]
    self.assertIn("python3 tests/affected.py --run", section)
    self.assertIn("background", section)
    self.assertIn("about one minute", section)
    self.assertIn("longer under load", section)
    self.assertIn("timeout over 180 s", section)
    self.assertIn("full discover once before done", section)

  def test_AgentsGuide_RoadmapSection_IsShorter(self) -> None:
    text = (Path(__file__).resolve().parents[1] / "AGENTS.md").read_text(encoding="utf-8")
    section = text.split("## Working on the roadmap", 1)[1].split("## House style", 1)[0]
    self.assertLess(len(section.encode("utf-8")), 3800)

  def test_AgentsGuide_RoadmapNote_Renders(self) -> None:
    # s351: the contributor's closing note renders the slice, as the relay's does.
    text = (Path(__file__).resolve().parents[1] / "AGENTS.md").read_text(encoding="utf-8")
    section = text.split("## Working on the roadmap", 1)[1].split("## House style", 1)[0]
    notes = [line for line in section.splitlines() if "slicer note " in line]
    self.assertTrue(notes)
    for line in notes:
      self.assertIn("--render", line)

  def test_AgentsGuide_LandingSection_PointsAtLandingDoc(self) -> None:
    # s235: the landing steps live in docs/landing.md; AGENTS.md keeps a stub.
    root = Path(__file__).resolve().parents[1]
    text = (root / "AGENTS.md").read_text(encoding="utf-8")
    roadmap = text.split("## Working on the roadmap", 1)[1].split("## House style", 1)[0]
    self.assertLessEqual(len(roadmap.encode("utf-8")), 3800 - 300)
    stub = " ".join(roadmap.split("### Landing a slice", 1)[1].split("\n**", 1)[0].split())
    self.assertIn("(docs/landing.md)", stub)
    self.assertIn("only when the owner asks", stub.lower())
    self.assertIn("`done` on `main`, never in a worktree", stub)
    landing = (root / "docs" / "landing.md").read_text(encoding="utf-8")
    for command in ("next --status review --start --ready --render", "slicer reject",
                    "git merge --no-ff", "slicer done"):
      self.assertIn(command, landing)

  def test_LandingDoc_NamesSchemaBumpMerge(self) -> None:
    # s290: Git runs `slicer merge-index` from PATH (the editable install of main), which
    # refuses a newer schema, so a bump is merged with a PATH shim running the branch's code.
    root = Path(__file__).resolve().parents[1]
    landing = (root / "docs" / "landing.md").read_text(encoding="utf-8")
    self.assertIn("\n## Schema bumps\n", landing)
    section = landing.split("\n## Schema bumps\n", 1)[1].split("\n## ", 1)[0]
    for name in ("SCHEMA_VERSION", "ROLES_VERSION", "CHANGELOG", "slicer-index",
                 "slicer-relay-roles", "merge-index", "merge-relay-roles"):
      self.assertIn(name, section)
    self.assertIn("PYTHONPATH=%s exec python3 -m slicer", section)
    self.assertIn('PATH="$shim:$PATH" git merge --no-ff', section)

  def test_Instructions_ImplementSection_LeavesTheCommandCatalogueToHelp(self) -> None:
    # S138: the loop keeps the reads it needs; the rest is `--help`'s job.
    section = ai.INSTRUCTIONS.split("## Implement one slice", 1)[1].split("\n## ", 1)[0]
    self.assertLess(len(section.split()), 350)
    for catalogue in ("slicer list --sort score", "slicer stats --json", "slicer log --json"):
      self.assertNotIn(catalogue, section)
    self.assertIn("slicer list --json", section)  # still needed to see claims
    self.assertIn("--help", section)

  def test_Instructions_Planning_AsksForScoresWithReasons(self) -> None:
    # S139: filed items arrive scored, so the queue sorts immediately.
    section = ai.INSTRUCTIONS.split("## Plan and record agreed work", 1)[1].split("## ", 1)[0]
    for flag in ("--importance", "--urgency", "--effort"):
      self.assertIn(flag, section)
    self.assertIn("reason", section)
    agents = (Path(__file__).resolve().parents[1] / "docs" / "agents.md").read_text(encoding="utf-8")
    convert = agents.split("### Convert an agreed roadmap", 1)[1].split("```", 2)[1]
    for field in ("importance", "urgency", "effort"):
      self.assertIn(field, convert)

  def test_Instructions_Compaction_AfterEachSlice(self) -> None:
    sentence = (
      "After the finish step and before claiming the next slice, compact or start a fresh "
      "session; state lives in slicer."
    )
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        self.assertIn(sentence, ai.instructions_text(finish))
        self.assertEqual(ai.instructions_text(finish).count(sentence), 1)
    self.assertIn(sentence, ai.INSTRUCTIONS)
    self.assertEqual(ai.INSTRUCTIONS.count(sentence), 1)
    section = ai.INSTRUCTIONS.split("## Between slices", 1)[1].split("## ", 1)[0]
    self.assertIn(sentence, section)
    self.assertIn(sentence, ai.rest_text())
    self.assertEqual(ai.rest_text().count(sentence), 1)
    rest_section = ai.rest_text().split("## Between slices", 1)[1].split("## ", 1)[0]
    self.assertIn(sentence, rest_section)
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, text, _err = repo.run("ai", "instructions")
      self.assertEqual(code, 0)
      self.assertIn(sentence, text)
      self.assertEqual(text.count(sentence), 1)
      code, text, _err = repo.run("ai", "instructions", "--rest")
      self.assertEqual(code, 0)
      self.assertIn(sentence, text)
      self.assertEqual(text.count(sentence), 1)


INSTALL_PATHS = (
  ".claude/skills/slicer/SKILL.md",
  ".agents/skills/slicer/SKILL.md",
  ".grok/skills/slicer/SKILL.md",
)


class AiSkillWriteTests(unittest.TestCase):
  """`ai skill --output` and `--install` write the bytes the command prints."""

  def project(self) -> support.TempRepo:
    repo = support.TempRepo()
    self.addCleanup(repo.close)
    self.assertEqual(repo.run("init")[0], 0)
    return repo

  def files(self, repo: support.TempRepo) -> dict[str, bytes]:
    return {
      str(p.relative_to(repo.root)): p.read_bytes()
      for p in repo.root.rglob("*") if p.is_file() and ".slicer" not in p.parts
    }

  def test_SkillOutput_WritesThePrintedBytesAndCreatesParents(self) -> None:
    repo = self.project()
    printed = repo.run("ai", "skill")[1]
    code, out, err = repo.run("ai", "skill", "--output", "deep/er/SKILL.md")
    self.assertEqual((code, err), (0, ""))
    self.assertEqual((repo.root / "deep/er/SKILL.md").read_bytes(), printed.encode("utf-8"))
    self.assertNotIn("name: slicer", out)
    self.assertIn(str(repo.root / "deep/er/SKILL.md"), out)
    self.assertEqual(list(self.files(repo)), ["deep/er/SKILL.md"])

  def test_SkillInstall_WritesTheThreeProjectPathsOnly(self) -> None:
    repo = self.project()
    printed = repo.run("ai", "skill")[1].encode("utf-8")
    code, out, err = repo.run("ai", "skill", "--install")
    self.assertEqual((code, err), (0, ""))
    self.assertEqual(self.files(repo), {path: printed for path in INSTALL_PATHS})
    for path in INSTALL_PATHS:
      self.assertIn(f"wrote {repo.root / path}", out)
      self.assertFalse((repo.root / path).is_symlink())
    self.assertFalse((repo.root / ".codex").exists())

  def test_SkillInstall_HandoffProject_InstallsTheHandoffText(self) -> None:
    repo = self.project()
    path = repo.root / ".slicer/config.json"
    data = json.loads(path.read_text())
    data["implement_finish"] = "handoff"
    path.write_text(json.dumps(data) + "\n")
    self.assertEqual(repo.run("ai", "skill", "--install")[0], 0)
    for dest in INSTALL_PATHS:
      self.assertEqual(repo.read(dest), ai.skill_text("handoff"))
      self.assertNotIn("slicer done", repo.read(dest))

  def test_SkillInstall_EqualDestination_IsRewrittenCleanly(self) -> None:
    repo = self.project()
    self.assertEqual(repo.run("ai", "skill", "--install")[0], 0)
    before = self.files(repo)
    code, out, err = repo.run("ai", "skill", "--install")
    self.assertEqual((code, err), (0, ""))
    self.assertEqual(self.files(repo), before)
    self.assertEqual(len(out.splitlines()), 3)

  def test_SkillInstall_DifferentContents_RefuseAndWriteNothing(self) -> None:
    repo = self.project()
    repo.write(INSTALL_PATHS[1], "my own skill\n")
    before = self.files(repo)
    for argv in (("--install",), ("--install", "--output", "also.md")):
      with self.subTest(argv=argv):
        code, out, err = repo.run("ai", "skill", *argv, "--json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["error"]["code"], "state")
        self.assertIn(INSTALL_PATHS[1], err)
        self.assertEqual(self.files(repo), before)

  def test_SkillInstall_Force_OverwritesDifferentContents(self) -> None:
    repo = self.project()
    repo.write(INSTALL_PATHS[1], "my own skill\n")
    code, out, err = repo.run("ai", "skill", "--install", "--force")
    self.assertEqual((code, err), (0, ""))
    for dest in INSTALL_PATHS:
      self.assertEqual(repo.read(dest), ai.skill_text())

  def test_SkillInstall_DirectoryDestination_IsRefused(self) -> None:
    repo = self.project()
    (repo.root / INSTALL_PATHS[0]).mkdir(parents=True)
    code, out, err = repo.run("ai", "skill", "--install", "--force", "--json")
    self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "state"))
    self.assertFalse((repo.root / INSTALL_PATHS[2]).exists())

  def test_SkillWrite_Json_ReportsSkillAndPathsWritten(self) -> None:
    repo = self.project()
    code, out, err = repo.run("ai", "skill", "--install", "--output", "x/SKILL.md", "--json")
    self.assertEqual((code, err), (0, ""))
    payload = json.loads(out)
    self.assertEqual(payload["skill"], ai.skill_text())
    self.assertEqual(
      payload["written"],
      [str(repo.root / "x/SKILL.md"), *(str(repo.root / p) for p in INSTALL_PATHS)],
    )

  def test_SkillWrite_OutputNamingAnInstallPath_IsWrittenOnce(self) -> None:
    repo = self.project()
    code, out, _ = repo.run("ai", "skill", "--install", "--output", INSTALL_PATHS[0], "--json")
    self.assertEqual(code, 0)
    written = json.loads(out)["written"]
    self.assertEqual(len(written), len(set(written)))
    self.assertEqual(len(written), 3)

  def test_SkillWrite_NeverReadsTheCommittedSkillFile(self) -> None:
    committed = (Path(__file__).resolve().parents[1] / "skills" / "slicer" / "SKILL.md").resolve()
    repo = self.project()
    real_bytes, real_text = Path.read_bytes, Path.read_text

    def guard(real):
      def wrapper(self_path, *args, **kwargs):
        if self_path.resolve() == committed:
          raise AssertionError("the committed skills/slicer/SKILL.md must not be read")
        return real(self_path, *args, **kwargs)
      return wrapper

    with patch.object(Path, "read_bytes", guard(real_bytes)), \
         patch.object(Path, "read_text", guard(real_text)):
      self.assertEqual(repo.run("ai", "skill", "--install")[0], 0)

  def test_SkillWrite_NoFlags_StillPrintsAndWritesNothing(self) -> None:
    repo = self.project()
    before = self.files(repo)
    code, out, err = repo.run("ai", "skill")
    self.assertEqual((code, err, out), (0, "", ai.skill_text()))
    self.assertEqual(self.files(repo), before)

  def test_SkillForce_WithoutAWriteFlag_IsUsage(self) -> None:
    repo = self.project()
    code, out, err = repo.run("ai", "skill", "--force", "--json")
    self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "usage"))
    self.assertEqual(self.files(repo), {})

  def test_SkillInstall_OutsideAProject_RefusesAndWritesNothing(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, out, err = repo.run("ai", "skill", "--install", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "state")
      self.assertEqual(list(repo.root.iterdir()), [])

  def test_SkillOutput_OutsideAProject_FallsBackToTheGenericText(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, out, err = repo.run("ai", "skill", "--output", "SKILL.md")
      self.assertEqual(code, 0)
      self.assertIn("printing the generic guide", err)
      self.assertEqual(repo.read("SKILL.md"), ai.skill_text())

  def test_SkillWrite_UnreadableProject_RefusesInsteadOfWritingTheGenericText(self) -> None:
    repo = self.project()
    (repo.root / ".slicer/index.json").write_text("{not json", encoding="utf-8")
    for argv in (("--install",), ("--output", "SKILL.md")):
      with self.subTest(argv=argv):
        code, _, _ = repo.run("ai", "skill", *argv)
        self.assertNotEqual(code, 0)
        self.assertEqual(self.files(repo), {})

  def test_SkillHelp_ListsTheWriteFlags(self) -> None:
    with redirect_stdout(io.StringIO()) as out:
      with self.assertRaises(SystemExit):
        cli.main(["ai", "skill", "--help"])
    text = " ".join(out.getvalue().split())
    for flag in ("--output", "--install", "--force"):
      self.assertIn(flag, text)


# The run report's tool feedback line names ork as a tool (s453, an owner decision), so the
# "names no project" checks on the contract text leave this one string out.
TOOL_FEEDBACK_TOOLS = "tool: slicer|ork|NAME"


class AiRelayTests(unittest.TestCase):
  """`ai relay` prints the slice relay and writes nothing."""

  def test_OrchestratorText_DoesNotSendToAiRelay(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        text = " ".join(ai.orchestrator_text(finish).split())
        self.assertNotRegex(text, r"slicer ai relay`[^.]*follow")
        self.assertNotIn("one-slice parts", text)
        self.assertIn("This text is your whole contract for one slice", text)

  def test_OrchestratorText_GateEveryBriefStop_SameAsRelayText(self) -> None:
    for finish in ("done", "handoff"):
      for kind in ("", "implementation report"):
        relay = ai.relay_text(finish, kind)
        orchestrator = ai.orchestrator_text(finish, kind)
        for heading in ("Gate", "Every brief", "Stop"):
          with self.subTest(finish=finish, kind=kind, heading=heading):
            marker = f"## {heading}\n\n"
            self.assertEqual(orchestrator.count(marker), 1)
            body = relay.split(marker, 1)[1].split("\n## ", 1)[0]
            self.assertEqual(orchestrator.split(marker, 1)[1].split("\n## ", 1)[0], body)

  def test_OrchestratorText_Order_HasNoOuterSteps(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        text = ai.orchestrator_text(finish)
        self.assertEqual(text.count("## Order\n\n"), 1)
        order = text.split("## Order\n\n", 1)[1].split("\n## ", 1)[0]
        self.assertNotRegex(order.lower(), r"relay-run (?:begin|end)|merge|land")
        for step in ("implementer", "review", "gate", "VERDICT: PASS", "closing note", "commit"):
          self.assertIn(step, order)
        self.assertIn(f"slicer {finish} ID", order)
        self.assertIn("Recording is advisory: a failed `relay-run` call never stops the relay.", text)

  def rule(self, finish: str, name: str) -> str:
    text = ai.orchestrator_text(finish)
    rules = text.split("## Rules\n\n", 1)[1].split("\n## ", 1)[0]
    bullet = next((b for b in rules.split("\n- ") if b.lstrip("- ").startswith(name)), "")
    self.assertTrue(bullet, f"no rule starting {name!r}")
    return " ".join(bullet.split())

  def test_OrchestratorText_OrderStep2_PointsToOnePassFixRound(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        text = ai.orchestrator_text(finish)
        order = text.split("## Order\n\n", 1)[1].split("\n## ", 1)[0]
        step2 = order.split("\n2. ", 1)[1].split("\n3. ", 1)[0]
        self.assertIn(
          "(a small fix round is checked and gated in one pass; see Rules)", " ".join(step2.split()))
        self.rule(finish, "A small fix round")  # the rule the step points to exists

  def test_OrchestratorText_SmallFixRound_ReviewAndGateInOnePass(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        rule = self.rule(finish, "A small fix round")
        for phrase in (
          "(accepted findings only, no new files)",
          "is checked and gated in one pass",
          "gives the VERDICT",
          "Anything larger gets a review round, then a gate round.",
        ):
          self.assertIn(phrase, rule)
        self.assertNotIn("resume the reviewer, who checks", rule)

  def test_OrchestratorText_SmallFixRound_ResumesTheReadOnlyRoleHoldingTheFindings(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        rule = self.rule(finish, "A small fix round")
        for phrase in (
          "resume the read-only role that raised those findings "
          "(the reviewer, the architect or the gate)",
          "which checks the new diff against them and gives the VERDICT",
        ):
          self.assertIn(phrase, rule)

  def test_OrchestratorText_PermissionDenied_StopsBeforeCommit(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        rule = self.rule(finish, "A role's slicer step")
        for phrase in (
          "denies",
          "do not run it yourself and do not work around it",
          "Stop before the commit with OUTCOME stopped",
          "put the denial's exact text under owner needed",
          "as a `blocker` question whose reasoning is that exact text",
          "with options such as `grant:` and `skip:`",
        ):
          self.assertIn(phrase, rule)

  def test_AiRelay_Json_CarriesCheckCommand(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      self.assertEqual(repo.run("init")[0], 0)
      self.assertEqual(json.loads(repo.run("ai", "relay", "--json")[1])["check_command"], "")
      lean = json.loads(repo.run("ai", "relay", "--json", "--lean")[1])
      self.assertEqual(lean["check_command"], "")
      self.assertEqual(repo.run("config", "check_command", "make test")[0], 0)
      self.assertEqual(json.loads(repo.run("ai", "relay", "--json")[1])["check_command"], "make test")
      lean = json.loads(repo.run("ai", "relay", "--json", "--lean")[1])
      self.assertEqual(lean["check_command"], "make test")
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, out, _ = repo.run("ai", "relay", "--json")
      self.assertEqual((code, json.loads(out)["check_command"]), (0, ""))

  def test_AiRelay_Json_ContractFollowsContractLine(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      with patch.object(ai, "contract_line", return_value="relay v1199-test"):
        for command in ("relay", "relay-orchestrator"):
          with self.subTest(command=command):
            code, out, _ = repo.run("ai", command, "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["contract"], "relay v1199-test")

  def test_AiRelayOrchestrator_FailedReview_NoReject(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      for command in ("relay-orchestrator", "relay"):
        text = repo.run("ai", command)[1]
        for phrase, present in (
          ("slicer reject", False),
          ('slicer note ID --text "Review FAIL: ..." --render', True),
          ("Record a failed review on the started item", True),
          ("Add `--kind` only when `note_kinds` configures a kind for reviews.", True),
        ):
          with self.subTest(command=command, phrase=phrase):
            if present:
              self.assertIn(phrase, text)
            else:
              self.assertNotIn(phrase, text)

  def contract_texts(self):
    """Both relay contracts in each finish mode, as (label, flattened text)."""
    for finish in ("done", "handoff"):
      for label, text in (("relay", ai.relay_text(finish)), ("orchestrator", ai.orchestrator_text(finish))):
        yield f"{label}-{finish}", " ".join(text.split())

  def test_RelayGate_Findings_EachCarriesFixOwnerOrLaterKind(self) -> None:
    for label, flat in self.contract_texts():
      with self.subTest(label=label):
        for phrase in (
          "every reviewer, UI pass and gate finding is tagged with one kind",
          "`fix`: goes to the fix round.",
          "`owner`: a design call for the owner, with 2 to 4 options and a preferred one.",
          "does not block the gate unless it is marked `blocker`.",
          "`later`: a follow-up item with a one-line title.",
        ):
          self.assertIn(phrase, flat)

  def test_RelayGate_ReviewFail_WrittenOnlyAfterVerdictFail(self) -> None:
    for label, flat in self.contract_texts():
      with self.subTest(label=label):
        for phrase in (
          "Write a `Review FAIL` note only after `VERDICT: FAIL`.",
          "A gate that passed writes none, even when a fix round follows it (UI edits, say).",
        ):
          self.assertIn(phrase, flat)

  def test_RelayEveryBrief_ReviewerUiPassGate_TagFindingsByKind(self) -> None:
    for label, flat in self.contract_texts():
      with self.subTest(label=label):
        self.assertIn(
          "Reviewer, UI pass and gate briefs tell the agent to tag each finding `fix`, `owner` or "
          "`later` as Gate defines, and to give an `owner` finding its 2 to 4 options and a preferred one.",
          flat,
        )

  def test_RelayRoles_UiPass_ReadOnlyBesideReviewerProjectMarksUiSlices(self) -> None:
    flat = " ".join(ai.relay_text().split("## Roles", 1)[1].split("## Setup", 1)[0].split())
    for phrase in (
      "The UI pass is read-only and edits nothing.",
      "It runs beside the reviewer on a slice the project marks as UI;",
      "the project says what counts as a UI slice.",
      "It returns triaged suggestions, each tagged with a finding kind, and, where the project "
      "can render, the changed views.",
      "The gate still decides.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, flat)

  def test_RelayOrder_UiPass_ParallelWithReviewerGateStillDecides(self) -> None:
    for finish in ("done", "handoff"):
      for label, text in (
        ("relay", ai.relay_text(finish)),
        ("orchestrator", ai.orchestrator_text(finish)),
      ):
        with self.subTest(label=label, finish=finish):
          order = " ".join(text.split("## Order\n\n", 1)[1].split("\n## ", 1)[0].split())
          for phrase in (
            "on a slice the project marks as UI, the UI pass runs in parallel with the reviewer",
            "the gate, which still decides",
          ):
            self.assertIn(phrase, order)

  def test_RelayContract_OrchestratorOrderJson_NamesUiPassInParallel(self) -> None:
    steps = ai.relay_contract(orchestrator=True)["order"]
    review = next(step["text"] for step in steps if step["step"] == 2)
    self.assertIn("the UI pass runs in parallel with the reviewer", review)
    self.assertIn("the gate, which still decides", review)

  def test_RelayEveryBrief_UiPass_SkillsThenVendorNeutralPromptAndRenders(self) -> None:
    for label, flat in self.contract_texts():
      with self.subTest(label=label):
        for phrase in (
          "The UI pass brief says the agent is read-only, edits nothing and makes no git writes, and "
          "tells it to load the skills the project's role matrix names for the UI pass;",
          "a vendor that cannot load skills gets the project's vendor-neutral UI prompt instead.",
          "It asks for each finding's kind and, where the project can render, the changed views.",
        ):
          self.assertIn(phrase, flat)

  UI_BRIEF_ITEM = (
    "whether the slice is a UI slice and whether the reviewer carries the UI pass, for a "
    "separate UI pass the skills the project's role matrix names for the UI pass or its "
    "vendor-neutral UI prompt"
  )

  def test_RelayHead_UiPass_NamedBesideTheReviewer(self) -> None:
    flat = " ".join(ai.relay_text().split("## Roles", 1)[0].split())
    self.assertIn("a reviewer (and, on a UI slice, a UI pass), an architect and a gate.", flat)

  def test_RelaySetup_RolesBullet_NamesUiPassBesideOrFoldedIntoReviewer(self) -> None:
    phrase = (
      "On a slice the project marks as UI, a UI pass runs beside the reviewer, or the reviewer "
      "carries it where the project folds it in by slice size."
    )
    bullet = next(item["text"] for item in ai.relay_contract()["setup"] if item["key"] == "roles")
    self.assertIn(phrase, bullet)
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        setup = " ".join(ai.relay_text(finish).split("## Setup", 1)[1].split("Wait for", 1)[0].split())
        self.assertIn(phrase, setup)

  def test_RelayOrder_OrchestratorBrief_NamesUiSliceFoldAndSkills(self) -> None:
    steps = ai.relay_contract()["order"]
    spawn = next(step["text"] for step in steps if step["step"] == 2)
    self.assertIn(self.UI_BRIEF_ITEM, spawn)
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        order = " ".join(ai.relay_text(finish).split("## Order", 1)[1].split("\n## ", 1)[0].split())
        self.assertIn(self.UI_BRIEF_ITEM, order)

  def test_OrchestratorText_Opening_BriefNamesUiSliceFoldAndSkills(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        opening = " ".join(ai.orchestrator_text(finish).split("## Rules", 1)[0].split())
        self.assertIn("Your brief names the slice, the worktree and branch,", opening)
        self.assertIn(self.UI_BRIEF_ITEM, opening)

  def test_RelayEveryBrief_UiPass_ProjectMayFoldItIntoReviewerBySize(self) -> None:
    for label, flat in self.contract_texts():
      with self.subTest(label=label):
        for phrase in (
          "The project may fold the UI pass into the reviewer by slice size,",
          "such as the reviewer on a small slice and a separate role on a larger one;",
          "where it does, the reviewer's brief also carries the UI pass brief, and no separate UI pass runs.",
        ):
          self.assertIn(phrase, flat)

  def test_RelayText_UiPass_NamesNoProjectSkillPathOrRule(self) -> None:
    for label, flat in self.contract_texts():
      with self.subTest(label=label):
        for token in ("tui-design", "frontend-design", "u10", "ork", "adj 165", "roles.ui-pass"):
          self.assertNotRegex(
            flat.replace(TOOL_FEEDBACK_TOOLS, "").casefold(),
            r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])",
          )

  def test_OrchestratorText_OwnerFinding_BlocksOnlyWhenBlocker(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        rule = self.rule(finish, "Stop and return without asking the owner")
        for phrase in (
          "An `owner` finding that is not a `blocker` does not stop the relay",
          "goes in the report as a numbered owner-needed question",
        ):
          self.assertIn(phrase, rule)
        self.assertNotIn('goes under "Owner needed"', rule)
        # The blocker wait is stated once, in Owner questions, and is not a stop.
        self.assertNotIn("blocker` owner finding stops", rule)
        questions = self.rule(finish, "Owner questions")
        self.assertIn(
          "A `blocker` is not a stop: wait for the answer as above, and return OUTCOME stopped "
          "only when you cannot wait for it (the harness cannot resume you, or the "
          "`relay-run ask` fails).",
          questions,
        )

  def test_RunReport_OwnerNeeded_NumberedQuestionWithS396Fields(self) -> None:
    template = next(
      line["template"] for line in ai.relay_contract()["report"]["lines"] if line["key"] == "owner_needed"
    )
    for field in (
      "owner needed: N. TITLE",
      "options: LABEL:SUMMARY; LABEL:SUMMARY",
      "recommend: LABEL",
      "blocker (optional)",
      "key: AREA.TOPIC (optional)",
      "reasoning: TEXT",
    ):
      with self.subTest(field=field):
        self.assertIn(field, template)
    self.assertNotIn("LIST", template)
    # Free text can hold `;` and `|`, so the free-text field is last and the template is format only.
    self.assertTrue(template.endswith(" | reasoning: TEXT"), template)
    self.assertNotIn("OR none", template)
    self.assertNotIn("one line per question", template)
    self.assertNotIn("(2 to 4)", template)
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        self.assertIn(template, ai.orchestrator_text(finish).split("## Run report", 1)[1])

  def test_RunReport_OwnerNeeded_QuestionsCountTowardLineLimit(self) -> None:
    self.assertEqual(ai.relay_contract()["report"]["max_lines"], 30)
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        flat = " ".join(ai.orchestrator_text(finish).split("## Run report", 1)[1].split())
        for phrase in (
          "At most 30 lines",
          "Each owner question is one line and counts toward the line limit.",
          "Number the questions from 1 and give each 2 to 4 options.",
          "Use no `|` in any value but `reasoning`, no `;` in a label or summary, and the first "
          "`:` ends the label.",
          "With no question, the line is `owner needed: none`.",
          "`reasoning` is the last field and takes the rest of the line.",
        ):
          self.assertIn(phrase, flat)

  def test_RunReport_ToolFeedback_LineCarriesToolKindProposalEvidence(self) -> None:
    lines = ai.relay_contract()["report"]["lines"]
    keys = [line["key"] for line in lines]
    self.assertIn("tool_feedback", keys)
    template = lines[keys.index("tool_feedback")]["template"]
    for field in (
      "tool feedback: N. ROLE",
      "tool: slicer|ork|NAME",
      "kind: friction|feature|deterministic-check",
      "proposal: TEXT",
    ):
      with self.subTest(field=field):
        self.assertIn(field, template)
    # Free text can hold `|`, so the free-text field is last and the template is format only.
    self.assertTrue(template.endswith(" | evidence: TEXT"), template)
    self.assertNotIn("OR none", template)
    self.assertEqual(ai.RELAY_TOOL_FEEDBACK_KINDS, ("friction", "feature", "deterministic-check"))
    self.assertIn("kind: " + "|".join(ai.RELAY_TOOL_FEEDBACK_KINDS), template)
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        self.assertIn(template, ai.orchestrator_text(finish).split("## Run report", 1)[1])

  def test_RunReport_ToolFeedback_NoneWhenEmptyAtMostThreeCounted(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        flat = " ".join(ai.orchestrator_text(finish).split("## Run report", 1)[1].split())
        for phrase in (
          "Each tool feedback entry is one line and counts toward the line limit.",
          "Number the entries from 1, start each with the role it came from, and carry at most "
          "3 in all: drop the rest.",
          "`evidence` is the last field and takes the rest of the line.",
          "With no entry, the line is `tool feedback: none`.",
        ):
          self.assertIn(phrase, flat)

  def test_RelayEveryBrief_EveryRole_MayAddToolFeedbackAndNeverActsOnIt(self) -> None:
    for label, flat in self.contract_texts():
      with self.subTest(label=label):
        for phrase in (
          "Every role, the read-only ones included, may end its report with up to 3 tool "
          "feedback lines in the run report's shape, about slicer or another tool: "
          "`friction`, `feature` or `deterministic-check`.",
          "The orchestrator carries them into its run report, each prefixed with the role, at "
          "most 3 in all.",
          "Tool feedback is advisory: it is not a finding, the gate never decides on it, and no "
          "role changes code, files an item or runs `slicer feedback` in the slice because of it.",
          "Put no secret in `evidence`.",
        ):
          self.assertIn(phrase, flat)

  def test_RelayStop_OwnerDecision_IsNotAStopConditionInJsonOrText(self) -> None:
    phrase = "an owner decision marked `blocker` is needed"
    for command in ("relay", "relay-orchestrator"):
      with self.subTest(command=command, part="json"):
        stop = ai.relay_contract(orchestrator=command == "relay-orchestrator")["stop"]
        self.assertNotIn(phrase, json.dumps(stop))
    for label, text in (("relay", ai.relay_text()), ("orchestrator", ai.orchestrator_text())):
      with self.subTest(command=label, part="text"):
        stop = " ".join(text.split("## Stop\n\n", 1)[1].split("\n## ", 1)[0].split())
        self.assertNotIn(phrase, stop)
        self.assertNotIn("or an owner decision is needed", stop)
        self.assertTrue(stop.startswith(
          "Stop when the same slice fails its gate three times, the spec turns out ambiguous or "
          "wrong, a harness permission check denies a role's slicer step, or a role's round ends "
          "in a vendor limit or an error exit and no eligible row is left to rerun it on"))
    self.assertEqual(len(ai.RELAY_STOP), 4)
    rule = self.rule("done", "Stop and return without asking the owner")
    self.assertNotIn("or an owner decision marked `blocker` is needed", rule)

  def test_RelayGate_Criteria_FixFindingsAndBlockerOwnerOnly(self) -> None:
    for label, flat in self.contract_texts():
      with self.subTest(label=label):
        self.assertIn(
          "no `fix` finding, no `blocker` owner finding, tests green",
          flat,
        )
        self.assertNotIn("no new issue of medium severity", flat)

  def setup_text(self, finish: str) -> str:
    return " ".join(ai.relay_text(finish).split("## Setup", 1)[1].split("Wait for", 1)[0].split())

  def test_RelaySetup_SpecCheckBullet_OptionalReadOnlyBatchBeforeWorktree(self) -> None:
    items = ai.relay_contract()["setup"]
    self.assertEqual(items[0]["key"], "spec_check")
    for finish in ("done", "handoff"):
      for label, flat in (
        ("json", items[0]["text"]),
        ("text", self.setup_text(finish)),
      ):
        with self.subTest(finish=finish, label=label):
          for phrase in (
            "whether to run a spec check on a batch of slices before any worktree exists",
            "It is optional.",
            "The owner answers the whole batch in one sitting.",
          ):
            self.assertIn(phrase, flat)

  def test_RelaySetup_SpecCheckBullet_AnswersFiledAsOwnerDecisionsAndCommittedOnMain(self) -> None:
    items = ai.relay_contract()["setup"]
    for finish in ("done", "handoff"):
      for label, flat in (
        ("json", items[0]["text"]),
        ("text", self.setup_text(finish)),
      ):
        with self.subTest(finish=finish, label=label):
          for phrase in (
            "records each answer in its slice as an `Owner decisions` paragraph with "
            '`slicer edit ID --section SECTION --append --text "Owner decisions: ..." --render`',
            "commits those filings on main before the worktree is cut",
            "a worktree starts at HEAD and an uncommitted filing never reaches it",
            "(SECTION being the section the question concerns)",
            "the owner authorizes that commit",
            "The brief carries the same paragraph.",
          ):
            self.assertIn(phrase, flat)

  def test_RelayRoles_SpecCheck_ReadOnlyReturnsReadyOrOwnerQuestions(self) -> None:
    flat = " ".join(ai.relay_text().split("## Roles", 1)[1].split("## Setup", 1)[0].split())
    for phrase in (
      "The spec check is optional, read-only and edits nothing.",
      "It runs before any worktree exists, on a batch of slices the owner picks.",
      "For each slice it returns `ready` or questions in the shape of the run report's "
      "`owner needed` line, each with 2 to 4 options, a preferred one, and `blocker` where "
      "the slice cannot go on without the answer.",
      "The outer session spawns it and reads its report. It has no matrix row, so the owner names "
      "its agent, model and reasoning effort at Setup like any role.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, flat)

  def test_RelayRoles_Implementer_ReAnchorsLineReferencesLateAtStart(self) -> None:
    flat = " ".join(ai.relay_text().split("## Roles", 1)[1].split("## Setup", 1)[0].split())
    self.assertIn(
      "Line numbers a slice cites may have moved since its spec was written; at start the "
      "implementer re-anchors them against the code in the worktree.",
      flat,
    )
    self.assertIn(
      "It does not re-anchor the line numbers a slice cites: the implementer does that late.", flat
    )

  def test_RelayOrder_OwnerAnswerMidRun_NoteInWorktreeAndResumedRoleBrief(self) -> None:
    step3 = next(step["text"] for step in ai.relay_contract()["order"] if step["step"] == 3)
    self.assertIn(
      "An owner answer given while the run waits goes in a note on the item in the worktree, "
      '`slicer note ID --text "Owner answer: ..." --render`, and in the resumed role\'s brief, '
      "not in the slice on main.",
      step3,
    )
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        order = " ".join(ai.relay_text(finish).split("## Order", 1)[1].split("\n## ", 1)[0].split())
        # The routing is stated once, in step 3; the paragraph points to it.
        self.assertIn("Owner answers: Order step 3 says where an owner answer goes.", order)
        self.assertNotIn("never reaches it through the slice on main", order)
        self.assertNotIn("The outer session records it against the slice worktree", order)

  def test_RelayOrder_OrchestratorBrief_NamesOwnerDecisionsAndAnswersSince(self) -> None:
    phrase = "the slice's `Owner decisions` paragraph and any owner answer since"
    spawn = next(step["text"] for step in ai.relay_contract()["order"] if step["step"] == 2)
    self.assertIn(phrase, spawn)
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        order = " ".join(ai.relay_text(finish).split("## Order", 1)[1].split("\n## ", 1)[0].split())
        self.assertIn(phrase, order)

  def test_RelayOrder_DecisionLog_ProjectRecordsExplicitlyPickedAnswersGenerically(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        order = " ".join(ai.relay_text(finish).split("## Order", 1)[1].split("\n## ", 1)[0].split())
        self.assertIn(
          "A project that keeps a decision log also records there a design answer the owner "
          "explicitly picked, not a default an agent assumed.",
          order,
        )

  def test_OrchestratorRules_OwnerAnswer_CarriedVerbatimIntoResumedRoleBrief(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        rule = self.rule(finish, "Owner answers")
        for phrase in (
          "an answer the outer session pastes in on resume is the owner's, not a role's report.",
          "Carry it verbatim, with the slice's `Owner decisions` paragraph, into the brief of "
          "the role you resume or start.",
          "The outer session has already recorded it as a note on the item in the worktree.",
        ):
          self.assertIn(phrase, rule)

  def test_RelayEveryBrief_OwnerDecisionsSpecCheckAndReAnchor_Carried(self) -> None:
    for label, flat in self.contract_texts():
      with self.subTest(label=label):
        for phrase in (
          "Every brief carries the slice's `Owner decisions` paragraph, when it has one, and "
          "each owner answer recorded in a note since, verbatim.",
          "The implementer brief says cited line numbers may have moved and to re-anchor them at start.",
          "The spec-check brief says the agent is read-only, edits nothing and makes no git "
          "writes, and asks for `ready` or `owner needed` lines for each slice.",
        ):
          self.assertIn(phrase, flat)

  def test_RelayEveryBrief_Implementer_SelfChecksDiffBeforeEachReview(self) -> None:
    for label, flat in self.contract_texts():
      with self.subTest(label=label):
        self.assertIn(
          "Before each review, fix rounds included, the implementer checks its own diff for "
          "concurrency and handle lifetime (locks, files and processes it opens are released on "
          "every path), for docs that describe the changed behaviour updated in the same diff, "
          "and for a test that fails when the new wiring is removed (a mutation that disconnects "
          "the call site), and fixes what it finds.",
          flat,
        )

  def test_RelayEveryBrief_ImplementerReport_CarriesSelfCheck(self) -> None:
    for label, flat in self.contract_texts():
      with self.subTest(label=label):
        self.assertIn(
          "The report is a diff stat, red lines, test counts, a mutation table, the implementer's "
          "self-check (each of the three: what it checked, or `n/a`) and deviations.",
          flat,
        )
        self.assertNotIn("a mutation table and deviations.", flat)

  def test_RelayEveryBrief_ReAnchor_NotRestated(self) -> None:
    for label, flat in self.contract_texts():
      with self.subTest(label=label):
        expected = 3 if label.startswith("relay-") else 1
        self.assertEqual(flat.lower().count("re-anchor"), expected)

  def test_RelaySpecCheck_Text_NamesNoProject(self) -> None:
    self.assertEqual(ai.RELAY_CONTRACT, 13)
    self.assertEqual([version for version, _ in ai.RELAY_CHANGES][-1], 13)
    for label, flat in self.contract_texts():
      with self.subTest(label=label):
        for token in ("ork", "adj", "s116", "s115", "roles.spec-check"):
          self.assertNotRegex(
            flat.replace(TOOL_FEEDBACK_TOOLS, "").casefold(),
            r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])",
          )

  def test_AiRelayOrchestrator_Text_NamesParentDisputesGateResume(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, text, _ = repo.run("ai", "relay-orchestrator")
    self.assertEqual(code, 0)
    flat = " ".join(text.split())
    for phrase in (
      "`slicer relay-run step RUN --role ROLE --agent AGENT --vendor VENDOR "
      "--model MODEL --reasoning REASONING --parent STEP --phase start --task TASK`",
      "where STEP is your own step id",
      '- Disputes: a reproduction the reviewer ran beats the implementer\'s "does not reproduce".',
      "A dispute inside the slice goes back to the implementer; one outside "
      "it goes in the report as a later note.",
      "- Gate: after FAIL, resume the agent that raised the blockers.",
      "Start a fresh reviewer only when that agent is gone or the fixes rewrote much of the diff.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, flat)

  def test_AiRelay_EveryBrief_ForbidsCdForEachRole(self) -> None:
    for finish in ("done", "handoff"):
      for label, text in (
        ("relay", ai.relay_text(finish)), ("orchestrator", ai.orchestrator_text(finish)),
      ):
        with self.subTest(label=label, finish=finish):
          brief = " ".join(text.split("## Every brief", 1)[1].split("\n## ", 1)[0].split())
          self.assertIn(
            "Every brief says that every role, the read-only ones included, uses absolute paths "
            "and `git -C` and never `cd`.", brief)

  def test_AiRelayOrchestrator_Resume_PinsHeadlessWorkdir(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        text = ai.orchestrator_text(finish)
        flat = " ".join(text.split())
        for phrase in (
          "A headless role you resume is given the slice worktree as its working directory, "
          "and you ask it to name the directory it ran in.",
          "Check that the directory it names is the slice worktree before you go on.",
        ):
          self.assertIn(phrase, flat)
        waiting = next(b for b in text.split("\n- ") if b.startswith("Waiting"))
        self.assertIn("in the slice worktree when it is headless, as the Gate rule below says", " ".join(waiting.split()))

  def test_Relay_OutsideProject_TextAndJsonHaveIdenticalContent(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, text, err = repo.run("ai", "relay")
      self.assertEqual(code, 0)
      self.assertIn("printing the generic guide", err)
      code, out, err = repo.run("ai", "relay", "--json")
      self.assertEqual(code, 0)
      self.assertIn("printing the generic guide", err)
      self.assertEqual({key: json.loads(out)[key] for key in ("contract", "relay")},
                       {"contract": "relay v13", "relay": text})
      self.assertEqual(text, ai.relay_text())
      before = repo.run("ai", "--json", "relay")
      after = repo.run("ai", "relay", "--json")
      self.assertEqual(before, after)
      self.assertEqual(list(repo.root.iterdir()), [])

  def test_Relay_HandoffProject_ClosesWithHandoffAndNeverDone(self) -> None:
    with support.TempRepo() as repo:
      self.assertEqual(repo.run("init")[0], 0)
      path = repo.root / ".slicer/config.json"
      data = json.loads(path.read_text())
      data["implement_finish"] = "handoff"
      data["handoff_requires_note_kind"] = "implementation report"
      path.write_text(json.dumps(data) + "\n")
      code, text, err = repo.run("ai", "relay")
      self.assertEqual((code, err), (0, ""))
      # A project with no role matrix yet gets the --init-roles line on top of the text.
      self.assertEqual(
        text, ai.relay_text("handoff", "implementation report", in_project=True),
      )
      self.assertIn("slicer handoff ID --render --check", text)
      # The relay wraps the sentence at 88 columns (s427): the words stay, the breaks move.
      self.assertIn(" ".join(ai.handoff_policy_text("implementation report").split()), " ".join(text.split()))
      # `--phase done` is a relay-run phase, not the finish command.
      self.assertNotIn("slicer done", text)
      self.assertNotIn("run done", text)

  def test_Relay_DoneProject_ClosesWithDone(self) -> None:
    close = 'slicer done ID --note "Describe the verified outcome" --render --check'
    self.assertEqual(ai.relay_text(), ai.relay_text("done"))
    self.assertIn(close, ai.relay_text("done"))
    with support.TempRepo() as repo:
      self.assertEqual(repo.run("init")[0], 0)
      code, text, err = repo.run("ai", "relay")
      self.assertEqual((code, err), (0, ""))
      self.assertEqual(text, ai.relay_text("done", in_project=True))
      self.assertIn(close, text)

  def test_Relay_NamesRolesOrderAndTheGateVerdictLine(self) -> None:
    text = ai.relay_text()
    for phrase in (
      "orchestrator",
      "implementer",
      "reviewer",
      "architect",
      "writes no product code",
      "read-only",
      "The reviewer's and the gate's independence is the rule in Stop.",
      "The owner chooses the models.",
      "worktree",
      "slicer start ID --render --strict",
      "red",
      "accepted findings",
      "mutation-checks",
      "VERDICT: PASS",
      "VERDICT: FAIL",
      "no `fix` finding",
      "proving test",
      "docs matching the code",
      "diff stat",
      "slicer show ID --json --lean",
      "slicer goals --json --lean",
      "slicer list --json --lean",
      "three times",
      "ambiguous",
      "permission check denies",
      ai.TRACKING_RULE,
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, " ".join(text.split()))
    self.assertLess(text.index("## Roles"), text.index("## Order"))
    self.assertLess(text.index("## Order"), text.index("## Gate"))
    self.assertLess(text.index("## Gate"), text.index("## Every brief"))
    self.assertLess(text.index("## Every brief"), text.index("## Stop"))
    self.assertLess(text.index("## Stop"), text.index("## Close"))

  def test_Relay_CommandExamples_AreAcceptedByTheParser(self) -> None:
    blob = "\n".join((
      ai.relay_text("done"),
      ai.relay_text("handoff"),
      ai.relay_text("handoff", "implementation report"),
    ))
    commands = re.findall(r"`(slicer [^`]+)`", blob)
    self.assertTrue(commands)
    parser = cli.build_parser()
    for command in commands:
      with self.subTest(command=command):
        parser.parse_args(shlex.split(command)[1:])

  def test_Relay_UiPassAndSpecCheckNameTheirLedgerRoles(self) -> None:
    orchestrator = " ".join(ai.orchestrator_text().split())
    self.assertIn("the UI pass as role `ui`", orchestrator)
    relay = " ".join(ai.relay_text().split())
    self.assertIn("The spec check runs before any orchestrator", relay)
    self.assertIn("with `--role spec-check` and no `--parent`", relay)
    self.assertIn(
      "ends that run with `slicer relay-run end RUN --outcome pass --close-steps done`", relay,
    )
    self.assertIn("(`--outcome stopped` if the owner stops it)", relay)

  def test_Relay_Heartbeat_SaysItEndsAWait(self) -> None:
    sentence = "A heartbeat on a waiting step ends its wait: do not heartbeat a step that waits."
    for label, text in (("relay", ai.relay_text()), ("orchestrator", ai.orchestrator_text())):
      with self.subTest(text=label):
        self.assertIn(sentence, " ".join(text.split()))

  def test_Relay_NamesNoVendorModelOrOutsidePath(self) -> None:
    blob = "\n".join((
      ai.relay_text("done"),
      ai.relay_text("handoff"),
      ai.relay_text("handoff", "implementation report"),
    )).casefold()
    self.assertIn("the owner chooses the models.", blob)
    for token in (
      "claude", "codex", "grok", "openai", "anthropic", "gemini", "gpt", "ollama",
      "http", "github.com", "/users", "\\",
    ):
      with self.subTest(token=token):
        self.assertNotIn(token, blob)

  def test_Relay_ReadsConfigAndIndex_WithoutLockingOrWriting(self) -> None:
    with support.TempRepo() as repo:
      self.assertEqual(repo.run("init")[0], 0)
      data = json.loads((repo.root / ".slicer/config.json").read_text())
      data["implement_finish"] = "handoff"
      (repo.root / ".slicer/config.json").write_text(json.dumps(data) + "\n")
      before = {p.relative_to(repo.root): p.read_bytes()
                for p in repo.root.rglob("*") if p.is_file()}
      with patch("slicer.store.project_lock", side_effect=AssertionError("lock")), \
           patch("slicer.store.load", side_effect=AssertionError("load")):
        code, text, err = repo.run("ai", "relay")
      self.assertEqual((code, err), (0, ""))
      self.assertIn("slicer handoff ID --render --check", text)
      # `--phase done` is a relay-run phase, not the finish command.
      self.assertNotIn("slicer done", text)
      self.assertNotIn("run done", text)
      after = {p.relative_to(repo.root): p.read_bytes()
               for p in repo.root.rglob("*") if p.is_file()}
      self.assertEqual(after, before)
      repo.write(".slicer/index.json", "{")
      before = {p.relative_to(repo.root): p.read_bytes()
                for p in repo.root.rglob("*") if p.is_file()}
      code, text, err = repo.run("ai", "relay")
      self.assertEqual(code, 0)
      self.assertEqual(text, ai.relay_text())
      self.assertIn("printing the generic guide", err)
      self.assertIn("done", text)
      after = {p.relative_to(repo.root): p.read_bytes()
               for p in repo.root.rglob("*") if p.is_file()}
      self.assertEqual(after, before)

  def test_TopLevelHelp_AiRow_NamesRelay(self) -> None:
    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
      with self.assertRaises(SystemExit):
        cli.main(["--help"])
    row = next(line for line in out.getvalue().splitlines() if line.strip().startswith("ai "))
    for name in ("instructions", "skill", "relay"):
      self.assertIn(name, row)

  def test_Instructions_PointToAiRelay(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        self.assertIn("`slicer ai relay`", ai.instructions_text(finish))
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, text, _err = repo.run("ai", "instructions")
      self.assertEqual(code, 0)
      self.assertIn("`slicer ai relay`", text)
      code, out, _err = repo.run("ai", "instructions", "--json")
      self.assertEqual(code, 0)
      self.assertIn("`slicer ai relay`", json.loads(out)["instructions"])

  def test_InstructionsRest_PointToAiRelay(self) -> None:
    self.assertIn("`slicer ai relay`", ai.rest_text())
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, out, _err = repo.run("ai", "instructions", "--rest", "--json")
      self.assertEqual(code, 0)
      self.assertIn("`slicer ai relay`", json.loads(out)["instructions"])

  def test_SkillText_RelayRequest_PointsToAiRelay(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        text = ai.skill_text(finish)
        self.assertIn(
          "When the owner asks for a slice relay, run `slicer ai relay` and confirm its "
          "Setup with the owner before creating the worktree.",
          text,
        )

  def test_SkillText_RelayMentions_AreOnlyTheRoutingAndRequestLines(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        lines = [line for line in ai.skill_text(finish).splitlines() if "relay" in line]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "- A slice relay: run `slicer ai relay` (see the end of this skill).")
        self.assertTrue(lines[1].startswith("When the owner asks for a slice relay,"))

  def test_RelayText_Setup_BeforeOrder(self) -> None:
    text = ai.relay_text()
    self.assertIn("## Setup", text)
    self.assertLess(text.index("## Roles"), text.index("## Setup"))
    self.assertLess(text.index("## Setup"), text.index("## Order"))

  def test_RelayText_Setup_NamesRolesModelsAndEndPoint(self) -> None:
    text = ai.relay_text()
    self.assertIn("## Setup", text)
    setup = text.split("## Setup", 1)[1].split("## Order", 1)[0]
    for phrase in (
      "Before the worktree exists",
      "size",
      "which roles run",
      "The architect is optional",
      "the owner decides",
      "agent, vendor, model and reasoning effort",
      "after the finish step",
      "after a commit on the slice branch",
      "landed",
      "Land only when the owner asks.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, setup)
    order = text.split("## Order", 1)[1].split("## Gate", 1)[0]
    self.assertIn("the architect, when the owner chose one", order)

  def test_RelayText_Setup_AsksWhetherToSplit(self) -> None:
    text = ai.relay_text()
    setup = " ".join(text.split("## Setup", 1)[1].split("## Order", 1)[0].split())
    for phrase in (
      "whether the implementation splits into parts",
      "The default is one implementer.",
      "parts with disjoint files and their own tests",
      "a slice too big for one implementer is two slices",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, setup)

  def test_AiRelay_HasSliversSectionAndSetupBullet(self) -> None:
    text = ai.relay_text()
    setup = " ".join(text.split("## Setup", 1)[1].split("## Order", 1)[0].split())
    for phrase in (
      "whether to sliver the slice. The default is no.",
      "confirms the sliver list and which slivers run in parallel with the owner",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, setup)
    self.assertLess(text.index("## Order"), text.index("## Slivers"))
    self.assertLess(text.index("## Slivers"), text.index("## Gate"))
    self.assertEqual(text.count("## Gate"), 1)
    self.assertEqual(text.count("Name the diff under review."), 1)
    slivers = " ".join(text.split("## Slivers", 1)[1].split("\n## ", 1)[0].split())
    for phrase in (
      "Eligibility",
      "effort 1 at any size",
      "effort 2 only when every sliver comes out at effort 1",
      "effort 3 never",
      "Filing",
      "on main before the worktree is cut",
      "`slicer add TITLE --parent ID`",
      "one `slicer import` file",
      "size S, effort 1",
      "the parent's tree and pass",
      "Order",
      "in the parent's worktree",
      "implement, review, gate, handoff",
      "one combined gate on the whole diff",
      "Parallel",
      "disjoint files and their own tests",
      "its own temp directory",
      "the full suite on the combined diff before the combined gate",
      "Escalation",
      "follow the matrix rule",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, slivers)
    # The section is generic text: the project's matrix is not needed to read it.
    self.assertIn("## Slivers", ai.relay_text("handoff", "implementation report", in_project=True))

  def test_RelayText_Roles_LeadImplementerOwnsTracking(self) -> None:
    text = ai.relay_text()
    roles_section = " ".join(text.split("## Roles", 1)[1].split("## Setup", 1)[0].split())
    for phrase in (
      "In a split, one lead implementer owns the slice",
      "runs `slicer start ID --render --strict`, the note and the finish step",
      "Part implementers change only their own files",
      "run no slicer command that writes",
      "The reviewer's and the gate's independence is the rule in Stop.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, roles_section)

  def test_RelayText_Order_SplitPartsThenOneReview(self) -> None:
    text = ai.relay_text()
    order = " ".join(text.split("## Order", 1)[1].split("## Gate", 1)[0].split())
    for phrase in (
      "In a split, the parts run in the slice worktree",
      "in parallel only when their files are disjoint, otherwise one after another",
      "The orchestrator runs the full suite on the combined diff",
      "one review and one gate cover the whole slice",
      "Accepted findings go back to the part that owns the file.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, order)

  def test_RelayText_EveryBrief_PartBriefNamesItsFiles(self) -> None:
    text = ai.relay_text()
    brief = " ".join(text.split("## Every brief", 1)[1].split(ai.TRACKING_RULE, 1)[0].split())
    for phrase in (
      "A part brief names the part's own files and the files it must not touch.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, brief)

  def test_RelayText_Handoff_StillOmitsDone(self) -> None:
    text = ai.relay_text("handoff", "implementation report")
    self.assertIn("## Setup", text)
    self.assertIn("slicer handoff ID --render --check", text)
    # `--phase done` is a relay-run phase, not the finish command.
    self.assertNotIn("slicer done", text.casefold())
    self.assertNotIn("run done", text.casefold())

  def test_RelayText_EveryBrief_NamesTempDirPerRole(self) -> None:
    text = ai.relay_text()
    brief = " ".join(text.split("## Every brief", 1)[1].split(ai.TRACKING_RULE, 1)[0].split())
    sentence = "Every brief names the role's own temp directory, and no two agents share one."
    self.assertIn(sentence, brief)
    self.assertEqual(" ".join(text.split()).count(sentence), 1)

  def test_RelayText_Reviewers_MakeNoGitWrites(self) -> None:
    text = ai.relay_text()
    brief = " ".join(text.split("## Every brief", 1)[1].split(ai.TRACKING_RULE, 1)[0].split())
    sentence = (
      "Reviewer, architect and gate briefs forbid git writes; a needed write stops and "
      "goes to the owner."
    )
    self.assertIn(sentence, brief)
    self.assertEqual(" ".join(text.split()).count(sentence), 1)

  def test_RelayText_Orchestrator_ReadsDiffsAsItsContractSays(self) -> None:
    text = ai.relay_text()
    roles_section = " ".join(text.split("## Roles", 1)[1].split("## Setup", 1)[0].split())
    phrase = "reads diffs as `slicer ai relay-orchestrator` says"
    self.assertIn(phrase, roles_section)
    self.assertEqual(" ".join(text.split()).count(phrase), 1)

  def test_RelayText_ParallelSlices_LandOneAtATime(self) -> None:
    text = ai.relay_text()
    order = " ".join(text.split("## Order", 1)[1].split("## Gate", 1)[0].split())
    flat = " ".join(text.split())
    for phrase in (
      "Run slices in parallel only when their files are disjoint.",
      "Review and land them one at a time",
      "When main moved and the slice branch takes a merge of main (Land step 3), rerun the "
      "suite on the merged branch.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, order)
        self.assertEqual(flat.count(phrase), 1)

  def test_RelayText_MergedBranchNoCodeFix_RegateIsSmallFixPass(self) -> None:
    for finish in ("done", "handoff"):
      text = ai.relay_text(finish)
      order = " ".join(text.split("## Order", 1)[1].split("\n## ", 1)[0].split())
      land = " ".join(text.split("## Land\n\n", 1)[1].split("\n## ", 1)[0].split())
      step6 = re.search(r"6\. (.*?) 7\. ", land).group(1)
      for label, body, phrases in (
        ("order", order, (
          "If it passes and the merge needed no code change beyond the merge drivers' and a "
          "rebaselined golden, the regate is the one-pass small-fix check: resume the read-only "
          "role that gave the last VERDICT on the merge diff alone.",
          "A merge that needs a code fix gets a fix round and the usual gate.",
        )),
        ("land step 6", step6, (
          "the regate is the one-pass small-fix check on the merge diff alone",
          "a merge that needs a code fix gets a fix round and the usual gate",
        )),
      ):
        for phrase in phrases:
          with self.subTest(finish=finish, label=label, phrase=phrase):
            self.assertIn(phrase, body)

  def test_RelayText_NoWaitingOnMerge(self) -> None:
    """The regate adds no hand-back line or wait state: every `waiting on:` the texts name
    is one that already existed, and the merged-branch rule is there to be checked."""
    for finish in ("done", "handoff"):
      for label, text in (("relay", ai.relay_text(finish)), ("orchestrator", ai.orchestrator_text(finish))):
        flat_text = " ".join(text.split())
        with self.subTest(finish=finish, label=label):
          self.assertLessEqual(set(re.findall(r"waiting on: (\S+)", flat_text)), {"ROLE", "owner"})
          self.assertNotRegex(flat_text, r"(?i)waiting on:? (?:the )?(?:merge|regate)")
      self.assertIn("the regate is the one-pass small-fix check", " ".join(ai.relay_text(finish).split()))

  def test_RelayText_FullSuite_RunsOncePerChange(self) -> None:
    text = ai.relay_text()
    order = " ".join(text.split("## Order", 1)[1].split("## Gate", 1)[0].split())
    flat = " ".join(text.split())
    for phrase in (
      "A whole-slice implementer runs the full suite once; in a split, parts run only "
      "their own tests and the orchestrator's run on the combined diff is the one full run.",
      "The orchestrator reruns the suite only if the diff changed after that run or main moved.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, order)
        self.assertEqual(flat.count(phrase), 1)

  def test_RelayText_FreshOrchestrator_PerSlice(self) -> None:
    text = ai.relay_text()
    order = " ".join(text.split("## Order", 1)[1].split("## Gate", 1)[0].split())
    flat = " ".join(text.split())
    for phrase in (
      "Each slice gets a fresh orchestrator, so no orchestrator carries one slice's "
      "context into the next.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, order)
        self.assertEqual(flat.count(phrase), 1)

  def test_RelayText_NamesRelayRunBeginStepEnd(self) -> None:
    repo = support.TempRepo()
    self.addCleanup(repo.close)
    self.assertEqual(repo.run("init")[0], 0)
    self.assertEqual(repo.run("relay-roles", "init", "--render")[0], 0)
    code, project, err = repo.run("ai", "relay")
    self.assertEqual((code, err), (0, ""))
    for label, text in (("generic", ai.relay_text()), ("project", project)):
      flat = " ".join(text.split())
      for phrase in (
        "`slicer relay-run begin ID --worktree PATH`, where PATH is the slice worktree.",
        "`slicer relay-run step RUN --role ROLE --agent AGENT --vendor VENDOR "
        "--model MODEL --reasoning REASONING --phase start --task TASK`",
        "`slicer relay-run step RUN --step STEP --phase done`",
        "`slicer relay-run end RUN --outcome pass --close-steps done`",
      ):
        with self.subTest(label=label, phrase=phrase):
          self.assertIn(phrase, flat)

  def test_RelayText_RelayRunCommands_PassUnknownFlagCheck(self) -> None:
    text = ai.relay_text()
    commands = [
      span for span in cli_common._BACKTICK_SPAN.findall(text) if span.startswith("slicer relay-run ")
    ]
    self.assertLessEqual({"begin", "step", "end"}, {span.split()[2] for span in commands})
    parser = cli._cached_parser()
    for command in commands:
      with self.subTest(command=command):
        self.assertEqual(cli_common._unknown_flags(parser, shlex.split(command)[1:]), [])

  def test_RelayText_RelayRunSentences_EachAppearsOnce(self) -> None:
    flat = " ".join(ai.relay_text().split())
    for sentence in (
      "`slicer relay-run step RUN --step STEP --phase start` re-records a long-running step "
      "as a heartbeat, so its run does not go stale after 30 minutes.",
      "End the run when its end point is reached, or when the relay or the owner stops it, with "
      "`slicer relay-run end RUN --outcome pass --close-steps done` (or `--outcome fail` or "
      "`stopped`, and `--close-steps fail` when the steps failed). It first marks each step "
      "still running, the orchestrator's own included, and without `--close-steps` it names "
      "those steps on stderr.",
      "Recording is advisory: a failed `relay-run` call never stops the relay.",
    ):
      with self.subTest(sentence=sentence):
        self.assertEqual(flat.count(sentence), 1)

  def test_AiRelay_ClosingNote_Renders(self) -> None:
    # s351: the closing note renders the slice, so the render is current once it lands.
    # Every `slicer note` line in the relay, orchestrator, instructions and skill outputs
    # carries --render, in each finish mode and with a required report kind. The relay
    # always names the closing note, and the orchestrator names it only when it hands off
    # (its done mode closes with `done`). instructions and skill name the ready-for-review
    # and kind notes, so each must print at least one note line.
    closing = 'slicer note ID --text "Describe the verified outcome" --render'
    for finish in ("done", "handoff"):
      for kind in ("", "implementation report"):
        with self.subTest(finish=finish, kind=kind):
          with support.TempRepo() as repo:
            self.assertEqual(repo.run("init")[0], 0)
            path = repo.root / ".slicer/config.json"
            data = json.loads(path.read_text())
            data["implement_finish"] = finish
            if kind:
              data["handoff_requires_note_kind"] = kind
            path.write_text(json.dumps(data) + "\n")
            for command in ("relay", "relay-orchestrator", "instructions", "skill"):
              with self.subTest(command=command):
                code, text, err = repo.run("ai", command)
                self.assertEqual((code, err), (0, ""))
                notes = [line for line in text.splitlines() if "slicer note " in line]
                # Review FAIL notes are separate from closing notes. The done-mode
                # orchestrator without a required kind closes with `slicer done --note`.
                closing_notes = [line for line in notes if '"Review FAIL:' not in line]
                names_note = not (command == "relay-orchestrator" and finish == "done" and not kind)
                self.assertEqual(bool(closing_notes), names_note)
                for line in notes:
                  self.assertIn("--render", line)
                if command == "relay" or (command == "relay-orchestrator" and finish == "handoff"):
                  self.assertIn(closing, text)

  def test_RelayTexts_ProseLines_FitIn88Columns(self):
    """Both texts, both finish modes, with and without a role matrix. Exempt: a line in a
    fenced block, a line of `## Roles matrix` (the project's table and the rule bullets
    `relay-roles` renders from its data, not contract prose), and a line that is one
    backticked `slicer` command alone (a wrap would split it)."""
    for finish in ("done", "handoff"):
      for matrix in (False, True):
        for command in (("relay",), ("relay-orchestrator",), ("relay-orchestrator", "--session")):
          with self.subTest(command=" ".join(command), finish=finish, matrix=matrix), support.TempRepo() as repo:
            for argv in (("init",), ("config", "implement_finish", finish)):
              code, out, err = repo.run(*argv)
              self.assertEqual((code, err), (0, ""), out)
            if matrix:
              code, out, err = repo.run("relay-roles", "init", "--render")
              self.assertEqual((code, err), (0, ""), out)
            code, out, err = repo.run("ai", *command)
            self.assertEqual((code, err), (0, ""), out)
            long, fenced, in_matrix = [], False, False
            for number, line in enumerate(out.splitlines(), 1):
              if line.startswith("## "):
                in_matrix = line == "## Roles matrix"
              if line.startswith("```"):
                fenced = not fenced
                continue
              if fenced or in_matrix or re.fullmatch(r"\s*`slicer [^`]+`[,.;:]?", line):
                continue
              if len(line) > 88:
                long.append(f"{number} ({len(line)}): {line}")
            self.assertEqual(long, [])

  def test_RelayTexts_NoteKindSet_ProseLinesFitIn88Columns(self):
    """s427: with `handoff_requires_note_kind` set, the policy sentence wraps like the rest
    of both relay texts. The exemptions are those of the test above."""
    for finish in ("done", "handoff"):
      for command in (("relay",), ("relay-orchestrator",), ("relay-orchestrator", "--session")):
        with self.subTest(command=" ".join(command), finish=finish), support.TempRepo() as repo:
          for argv in (
            ("init",),
            ("config", "implement_finish", finish),
            ("config", "handoff_requires_note_kind", "implementation report"),
          ):
            code, out, err = repo.run(*argv)
            self.assertEqual((code, err), (0, ""), out)
          code, out, err = repo.run("ai", *command)
          self.assertEqual((code, err), (0, ""), out)
          self.assertIn("handoff_requires_note_kind", out)
          long, fenced, in_matrix = [], False, False
          for number, line in enumerate(out.splitlines(), 1):
            if line.startswith("## "):
              in_matrix = line == "## Roles matrix"
            if line.startswith("```"):
              fenced = not fenced
              continue
            if fenced or in_matrix or re.fullmatch(r"\s*`slicer [^`]+`[,.;:]?", line):
              continue
            if len(line) > 88:
              long.append(f"{number} ({len(line)}): {line}")
          self.assertEqual(long, [])

  def test_RunReport_QuestionValueRule_IsTheSentenceAskEnforces(self):
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        report = " ".join(ai.orchestrator_text(finish).split("## Run report", 1)[1].split())
        self.assertNotIn("no `;` in a SUMMARY", report)
        self.assertIn(" ".join(relayrun.QUESTION_VALUE_RULE.split()), report)
    rule = " ".join(relayrun.QUESTION_VALUE_RULE.split())
    for phrase in (
      "Use no `|` in any value but `reasoning`",
      "no `;` in a label or summary",
      "the first `:` ends the label",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, rule)


class AiRelayOrchestratorSessionTests(unittest.TestCase):
  """`ai relay-orchestrator --session` is the contract of a session that orchestrates every
  slice itself (s409): it begins and ends the run, asks the owner directly and runs Approve
  and Land, with no hand-back. Gate, Every brief, Stop and Conformance stay shared."""

  def rules(self, text: str) -> str:
    return " ".join(text.split("## Rules\n\n", 1)[1].split("\n## ", 1)[0].split())

  def test_AiRelayOrchestratorSession_Text_OwnsBeginEndAndLand(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        text = " ".join(ai.orchestrator_text(finish, session=True).split())
        for phrase in (
          "`slicer relay-run begin ID --worktree PATH`",
          "`slicer relay-run end RUN --outcome pass --close-steps done`",
          "--role orchestrator --agent AGENT",
          "its Land section",
          "Between slices, compact or start a fresh session",
        ):
          self.assertIn(phrase, text)
        self.assertNotIn("outer session that spawned you", text)
        self.assertNotIn("Never run `relay-run begin`", text)

  def test_AiRelayOrchestratorSession_Text_HasNoHandBack(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        text = ai.orchestrator_text(finish, session=True)
        rules = self.rules(text)
        self.assertNotIn("waiting on: ROLE AGENT-ID", " ".join(text.split()))
        self.assertNotIn("hand-back", rules)
        # The one `waiting on:` in Rules is the outer-session redirect, not a rule for this session.
        self.assertEqual(rules.count("waiting on:"), 1)
        self.assertIn("ending a turn with `waiting on:`", rules)
        self.assertIn("`slicer relay-run ask RUN --step STEP", rules)
        self.assertIn("put each owner question to the owner in this session", rules)

  def test_AiRelayOrchestratorSession_SharedSections_MatchRelay(self) -> None:
    for finish in ("done", "handoff"):
      for kind in ("", "implementation report"):
        relay = ai.relay_text(finish, kind)
        session = ai.orchestrator_text(finish, kind, session=True)
        for heading in ("Gate", "Every brief", "Stop", "Conformance"):
          with self.subTest(finish=finish, kind=kind, heading=heading):
            marker = f"## {heading}\n\n"
            self.assertEqual(session.count(marker), 1)
            body = relay.split(marker, 1)[1].split("\n## ", 1)[0]
            self.assertEqual(session.split(marker, 1)[1].split("\n## ", 1)[0], body)

  def test_AiRelayOrchestratorSession_Json_CarriesSessionFlag(self) -> None:
    keys = [
      "contract", "pinned", "orchestrator", "order", "report", "outcomes", "stop", "changes",
      "gate", "finding_kinds", "conformance", "tool_feedback",
    ]
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      self.assertEqual(repo.run("init")[0], 0)
      code, out, err = repo.run("ai", "relay-orchestrator", "--session", "--json")
      self.assertEqual((code, err), (0, ""), out)
      payload = json.loads(out)
      self.assertEqual(list(payload), keys + ["session"])
      self.assertIs(payload["session"], True)
      self.assertEqual(payload["orchestrator"], ai.orchestrator_text("done", session=True))
      prose = " ".join(payload["orchestrator"].split())
      for step in payload["order"]:
        self.assertIn(step["text"], prose)
      lean = json.loads(repo.run("ai", "relay-orchestrator", "--session", "--json", "--lean")[1])
      self.assertIs(lean["session"], True)
      plain = json.loads(repo.run("ai", "relay-orchestrator", "--json")[1])
      self.assertEqual(list(plain), keys)
      self.assertEqual(plain["orchestrator"], ai.orchestrator_text("done"))
      for part in ("gate", "finding_kinds", "conformance"):
        self.assertEqual(payload[part], plain[part])

  def test_AiRelay_Roles_PointsToSessionVariant(self) -> None:
    text = " ".join(ai.relay_text().split())
    self.assertIn(
      "The owner may choose the session variant at Setup, and an agent that cannot nest "
      "subagents has no other choice: the outer session is also the orchestrator and follows "
      "`slicer ai relay-orchestrator --session` itself, compacting or starting a fresh session "
      "between slices.",
      text,
    )

  def test_AiRelayOrchestratorSession_Commands_AcceptedByTheParser(self) -> None:
    parser = cli.build_parser()
    for finish in ("done", "handoff"):
      commands = re.findall(r"`(slicer [^`]+)`", ai.orchestrator_text(finish, session=True))
      self.assertTrue(commands)
      for command in commands:
        with self.subTest(finish=finish, command=command):
          parser.parse_args(shlex.split(command)[1:])

  def test_AiRelayOrchestratorSession_Text_NamesTheOuterSessionAndMainLanding(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        rules = self.rules(ai.orchestrator_text(finish, session=True))
        for phrase in (
          "except Approve and Land (Order step 5), which run on main as `slicer ai relay`'s "
          "Land section says",
          "you are that outer session: wait for the owner in this session and record answers "
          "yourself",
        ):
          self.assertIn(phrase, rules)
        # The limit fallback is variant-neutral in Stop, so the session needs no sentence of its own.
        self.assertNotIn("restarts the session on the next row", rules)
    self.assertNotIn("you are that outer session", self.rules(ai.orchestrator_text("done")))

  def test_RelayContract_SessionWithoutOrchestrator_RaisesValueError(self) -> None:
    with self.assertRaises(ValueError):
      ai.relay_contract("done", session=True)


class AiRelayRolesTests(unittest.TestCase):
  """`ai relay --init-roles` writes the role matrix; `ai relay-roles` and `ai relay` read it.

  The matrix is `.slicer/relay-roles.json` (s257); `tests/test_relay_roles.py` covers the
  `relay-roles` commands themselves and this class keeps the `ai` entry points honest.
  """

  ROLES = ".slicer/relay-roles.json"

  def project(self) -> support.TempRepo:
    repo = support.TempRepo()
    self.addCleanup(repo.close)
    self.assertEqual(repo.run("init")[0], 0)
    return repo

  def with_matrix(self) -> support.TempRepo:
    repo = self.project()
    self.assertEqual(repo.run("relay-roles", "init", "--render")[0], 0)
    return repo

  def snapshot(self, repo: support.TempRepo) -> dict[str, bytes]:
    return {
      str(p.relative_to(repo.root)): p.read_bytes()
      for p in repo.root.rglob("*") if p.is_file() and p.name != "lock"
    }

  def test_RelayInitRoles_NoFile_WritesSkeletonRowsAndRules(self) -> None:
    repo = self.project()
    code, out, err = repo.run("ai", "relay", "--init-roles", "--json")
    self.assertEqual((code, err), (0, ""))
    self.assertEqual(json.loads(out), {"written": [str(repo.root / self.ROLES)]})
    data = json.loads(repo.read(self.ROLES))
    self.assertEqual(
      [(row["role"], row["agent"]) for row in data["rows"]],
      [("implementer", "Claude Code"), ("implementer", "Codex"), ("implementer", "Claude Code"),
       ("implementer", "Claude Code"), ("implementer", "Codex"), ("implementer", "Claude Code"),
       ("implementer", "Claude Code"), ("implementer", "Codex"), ("implementer", "Claude Code"),
       ("reviewer", "Claude Code"), ("reviewer", "Claude Code"), ("reviewer", "Claude Code"),
       ("gate", "Claude Code"), ("architect", "Claude Code"),
       ("orchestrator", "Claude Code"), ("orchestrator", "Codex")],
    )
    self.assertEqual(len(data["rules"]), 11)
    self.assertEqual(repo.run("check")[0], 0)

  def test_RelayInitRoles_FileExists_RefusesWithoutForce(self) -> None:
    repo = self.with_matrix()
    before = self.snapshot(repo)
    code, out, err = repo.run("ai", "relay", "--init-roles", "--json")
    self.assertEqual(code, 2)
    self.assertEqual(json.loads(out)["error"]["code"], "state")
    self.assertIn("--force", err)
    self.assertEqual(self.snapshot(repo), before)

  def test_RelayInitRoles_Force_ReplacesFile(self) -> None:
    repo = self.with_matrix()
    self.assertEqual(repo.run("relay-roles", "remove", "r1")[0], 0)
    code, out, err = repo.run("ai", "relay", "--init-roles", "--force")
    self.assertEqual((code, err), (0, ""))
    self.assertEqual(len(json.loads(repo.read(self.ROLES))["rows"]), 16)

  def test_RelayInitRoles_ForceWithoutInitRoles_IsUsageError(self) -> None:
    repo = self.project()
    before = self.snapshot(repo)
    code, out, err = repo.run("ai", "relay", "--force", "--json")
    self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "usage"))
    self.assertEqual(self.snapshot(repo), before)

  def test_RelayInitRoles_OutsideProject_RefusesAndWritesNothing(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, out, err = repo.run("ai", "relay", "--init-roles", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "state")
      self.assertEqual(list(repo.root.iterdir()), [])

  def test_Relay_MatrixPresent_EmbedsItsRenderUnderRolesMatrixHeading(self) -> None:
    repo = self.with_matrix()
    code, out, err = repo.run("ai", "relay")
    self.assertEqual((code, err), (0, ""))
    embedded = roles.render_markdown(roles.skeleton(), level=2)
    self.assertIn("## Roles matrix\n\n" + embedded.rstrip("\n") + "\n\n## Order", out)
    self.assertNotIn("# Relay roles", out)
    setup = " ".join(out.split("## Setup", 1)[1].split("## Roles matrix", 1)[0].split())
    self.assertIn(
      "Propose the lineup (agent, vendor, model and reasoning effort for each role) from the matrix below.",
      setup,
    )
    self.assertNotIn("relay-roles init", out)
    code, out_json, err = repo.run("ai", "relay", "--json")
    self.assertEqual((code, err), (0, ""))
    self.assertEqual(json.loads(out_json)["relay"].rstrip("\n"), out.rstrip("\n"))

  def test_Relay_MatrixPresent_SetupNamesTheRecommendCommand(self) -> None:
    repo = self.with_matrix()
    code, out, err = repo.run("ai", "relay")
    self.assertEqual((code, err), (0, ""))
    setup = out.split("## Setup", 1)[1].split("## Roles matrix", 1)[0]
    self.assertIn(
      "`slicer relay-roles recommend ID --well-specified yes|no --split yes|no`", setup,
    )

  def test_Relay_MatrixPresent_SetupTellsPartsToPassSplitYes(self) -> None:
    repo = self.with_matrix()
    code, out, err = repo.run("ai", "relay")
    self.assertEqual((code, err), (0, ""))
    setup = out.split("## Setup", 1)[1].split("## Roles matrix", 1)[0]
    self.assertIn(
      "Pass `--split yes` for a part of a split slice and `--split no` for a whole one.",
      " ".join(setup.split()),
    )

  def test_Relay_NoMatrixOrOutsideProject_DoesNotNameRecommend(self) -> None:
    repo = self.project()
    self.assertNotIn("recommend", repo.run("ai", "relay")[1])
    self.assertNotIn("recommend", ai.relay_text())
    self.assertNotIn("recommend", ai.relay_text("done", in_project=True))

  def test_Relay_NoMatrix_SetupNamesRelayRolesInit(self) -> None:
    repo = self.project()
    code, out, err = repo.run("ai", "relay")
    self.assertEqual((code, err), (0, ""))
    self.assertNotIn("## Roles matrix", out)
    setup = out.split("## Setup", 1)[1].split("## Order", 1)[0]
    self.assertIn("`slicer relay-roles init`", setup)
    self.assertEqual(out, ai.relay_text("done", in_project=True))

  def test_Relay_OutsideProject_PrintsGenericTextWithoutRoles(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, text, err = repo.run("ai", "relay")
      self.assertEqual(code, 0)
      self.assertIn("printing the generic guide", err)
      self.assertEqual(text, ai.relay_text())
      self.assertNotIn("Roles matrix", text)
      self.assertNotIn("relay-roles init", text)
    with self.subTest(case="unreadable index beside a matrix"):
      repo = self.with_matrix()
      repo.write(".slicer/index.json", "{")
      code, text, err = repo.run("ai", "relay")
      self.assertEqual(code, 0)
      self.assertIn("printing the generic guide", err)
      self.assertEqual(text, ai.relay_text())

  def test_RelayRoles_TextAndJsonHaveIdenticalContent(self) -> None:
    repo = self.with_matrix()
    code, text, err = repo.run("ai", "relay-roles")
    self.assertEqual((code, err), (0, ""))
    self.assertTrue(text.startswith("# Relay roles\n"))
    code, out, err = repo.run("ai", "relay-roles", "--json")
    self.assertEqual((code, err), (0, ""))
    self.assertEqual(json.loads(out)["relay_roles"], text)
    self.assertEqual(text, roles.render_markdown(roles.skeleton()))

  def test_RelayRoles_NoFile_ExitsTwoWithCodeAndNamesInit(self) -> None:
    repo = self.project()
    code, out, err = repo.run("ai", "relay-roles", "--json")
    self.assertEqual(code, 2)
    error = json.loads(out)["error"]
    self.assertEqual(error["code"], "no_relay_roles")
    self.assertIn("slicer relay-roles init", error["message"])
    self.assertIn("slicer relay-roles init", err)
    self.assertFalse((repo.root / self.ROLES).exists())

  def test_RelayRoles_ReadsWithoutLockingOrWriting(self) -> None:
    repo = self.with_matrix()
    before = self.snapshot(repo)
    with patch("slicer.store.project_lock", side_effect=AssertionError("lock")), \
         patch("slicer.store.load", side_effect=AssertionError("load")):
      code, out, err = repo.run("ai", "relay-roles", "--json")
    self.assertEqual((code, err), (0, ""))
    self.assertIn("rows", json.loads(out))
    self.assertEqual(self.snapshot(repo), before)

  def test_RelayRoles_OutsideProject_RefusesWithStateCode(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      code, out, err = repo.run("ai", "relay-roles", "--json")
      self.assertEqual(code, 2)
      self.assertEqual(json.loads(out)["error"]["code"], "state")
      self.assertEqual(list(repo.root.iterdir()), [])

  def test_Skill_RelayLine_PointsToRelayRolesCommands(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        lines = [
          line for line in ai.skill_text(finish).splitlines()
          if "When the owner asks for a slice relay" in line
        ]
        self.assertEqual(len(lines), 1)
        self.assertIn("`slicer relay-roles show`", lines[0])
        self.assertIn("never from `.slicer/relay-roles.json`", lines[0])

  def test_Instructions_PointToRelayRolesShow(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        self.assertIn("`slicer relay-roles show`", ai.instructions_text(finish))
    self.assertIn("`slicer relay-roles show`", ai.rest_text())

  def test_CommandsDoc_ListsRelayRolesAndInitRoles(self) -> None:
    root = Path(__file__).resolve().parents[1]
    rows = [
      line for line in (root / "docs" / "commands.md").read_text(encoding="utf-8").splitlines()
      if line.startswith("| `")
    ]
    init = [row for row in rows if row.startswith("| `ai relay --init-roles")]
    roles = [row for row in rows if row.startswith("| `ai relay-roles`")]
    self.assertEqual(len(init), 1)
    self.assertEqual(len(roles), 1)
    for flag in ("--init-roles", "--force", ".slicer/relay-roles.json"):
      self.assertIn(flag, init[0])
    self.assertIn("no_relay_roles", roles[0])

  def test_AgentsDoc_DocumentsRelayRolesPayloadAndCode(self) -> None:
    root = Path(__file__).resolve().parents[1]
    text = (root / "docs" / "agents.md").read_text(encoding="utf-8")
    self.assertIn("`ai relay-roles`", text)
    self.assertIn("`relay_roles`", text)
    self.assertIn("| `no_relay_roles` |", text)

  def test_CommandsDoc_ListsRelayRolesRecommend(self) -> None:
    root = Path(__file__).resolve().parents[1]
    rows = [
      line for line in (root / "docs" / "commands.md").read_text(encoding="utf-8").splitlines()
      if line.startswith("| `relay-roles recommend ID ")
    ]
    self.assertEqual(len(rows), 1)
    for word in ("--well-specified", "--split", "no_relay_roles", "no_such_item", "first row"):
      self.assertIn(word, rows[0])

  def test_AgentsDoc_DocumentsRelayRolesRecommendPayload(self) -> None:
    root = Path(__file__).resolve().parents[1]
    rows = [
      line for line in (root / "docs" / "agents.md").read_text(encoding="utf-8").splitlines()
      if line.startswith("| `relay-roles recommend`")
    ]
    self.assertEqual(len(rows), 1)
    self.assertIn("{id, well_specified, split, sliver, roles, unmatched}", rows[0])
    self.assertIn("no_relay_roles", rows[0])

  def test_Relay_NonUtf8Matrix_IsCorruptExitThree(self) -> None:
    repo = self.project()
    path = repo.root / self.ROLES
    path.write_bytes(b"\xff\xfe not UTF-8\n")
    for argv in (("ai", "relay-roles", "--json"), ("ai", "relay", "--json")):
      with self.subTest(argv=argv):
        code, out, err = repo.run(*argv)
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out)["error"]["code"], "corrupt")


class AiModuleTests(unittest.TestCase):
  def test_AiModule_Imports_ReachNoStateModule(self) -> None:
    source = (Path(support.__file__).resolve().parents[1] / "src" / "slicer" / "ai.py").read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
      if isinstance(node, ast.ImportFrom) and node.module == "slicer":
        imported.update(alias.name for alias in node.names)
      elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("slicer."):
        imported.add(node.module.split(".")[1])
      elif isinstance(node, ast.Import):
        imported.update(alias.name.split(".")[1] for alias in node.names if alias.name.startswith("slicer."))
    self.assertFalse(imported & {"ops", "render", "roles", "store", "templates"}, sorted(imported))


class AiRelayBriefTests(unittest.TestCase):
  def project(self):
    repo = support.TempRepo()
    self.addCleanup(repo.close)
    for args in (("init",), ("relay-roles", "init"), ("add", "Build the thing", "--id", "S01", "--size", "M", "--effort", "2"),
                 ("promote", "S01"),
                 ("edit", "S01", "--section", "Implement", "--text", "Build it"),
                 ("edit", "S01", "--section", "Check", "--text", "Test it")):
      code, out, err = repo.run(*args)
      self.assertEqual(code, 0, out + err)
    return repo

  def brief(self, repo, *extra, item="S01"):
    return repo.run("ai", "relay-brief", item, "--worktree", str(repo.root),
                    "--branch", "feature/brief", "--run", "run-example", "--step", "7",
                    "--well-specified", "yes", "--split", "no", *extra)

  def payload(self, repo, *extra):
    code, out, err = self.brief(repo, *extra, "--json", "--lean")
    self.assertEqual(code, 0, out + err)
    return json.loads(out)

  def test_AiRelayBrief_Json_CarriesCheckCommand(self):
    repo = self.project()
    self.assertEqual(self.payload(repo)["check_command"], "")
    self.assertEqual(repo.run("config", "check_command", "make test")[0], 0)
    self.assertEqual(self.payload(repo)["check_command"], "make test")

  def test_AiRelayBrief_Filled_ContainsIdentityAndRun(self):
    repo = self.project()
    text = self.payload(repo)["brief"]
    for expected in ("`S01: Build the thing`", "Slice: S01, size M, effort 2.", str(repo.root), "feature/brief", "RUN=run-example", "step: 7", "size M", "effort 2", "slicer ai relay-orchestrator"):
      self.assertIn(expected, text)
    self.assertEqual(self.brief(repo)[1], text)

  def test_AiRelayBrief_MatrixChange_UsesRecommendRows(self):
    repo = self.project()
    repo.run("relay-roles", "set", "r7", "--model", "changed-model")
    payload = self.payload(repo)
    recommended = json.loads(repo.run("relay-roles", "recommend", "S01", "--well-specified", "yes", "--split", "no", "--json")[1])
    self.assertEqual(payload["roles"], recommended["roles"])
    for expected in ("changed-model", "no architect", "orchestrator: r15", "reviewer: r10", "gate: r13", "Claude Code", "Claude", "high"):
      self.assertIn(expected, payload["brief"])

  def test_AiRelayBrief_PreferredAgent_UsesAcceptedRows(self):
    repo = self.project()
    text = self.payload(repo, "--prefer-agent", "Codex")["brief"]
    self.assertIn("implementer: r8 | Codex | OpenAI | gpt-6.1-terra | high", text)
    self.assertIn("orchestrator: r16 | Codex | OpenAI | gpt-6.1-sol | high", text)

  def test_AiRelayBrief_SelectedRole_OverridesPreference(self):
    repo = self.project()
    text = self.payload(repo, "--prefer-agent", "Codex", "--select", "implementer=r9", "--select", "orchestrator=r15")["brief"]
    self.assertIn("implementer: r9 | Claude Code | Claude | sonnet | high", text)
    self.assertIn("orchestrator: r15 | Claude Code | Claude | opus | high", text)

  def test_AiRelayBrief_HandoffProject_HasFinishOverride(self):
    repo = self.project()
    repo.run("config", "implement_finish", "handoff")
    text = self.payload(repo)["brief"]
    self.assertIn("slicer start S01 --render --strict", text)
    self.assertIn('After VERDICT: PASS, run `slicer note S01 --text "Ready for review: ..." --render`', text)
    self.assertIn("then `slicer handoff S01 --render --check`", text)
    self.assertIn("Never run done in the worktree", text)

  def test_AiRelayBrief_NoteKind_RequiresKindAfterPass(self):
    repo = self.project()
    repo.run("config", "implement_finish", "handoff")
    repo.run("config", "note_kinds", '["implementation report"]')
    repo.run("config", "handoff_requires_note_kind", "implementation report")
    self.assertIn("--kind 'implementation report' --text \"Ready for review: ...\" --render", self.payload(repo)["brief"])

  def test_AiRelayBrief_DoneProject_NoOverride(self):
    repo = self.project()
    self.assertNotIn("Finish override", self.payload(repo)["brief"])

  def test_AiRelayBrief_Parallel_NamesOnlyOtherSlices(self):
    repo = self.project()
    repo.run("add", "Other", "--id", "S02")
    repo.run("add", "Third", "--id", "S03")
    text = self.payload(repo, "--parallel", "S02", "--parallel", "S01", "--parallel", "S03", "--parallel", "S02")["brief"]
    self.assertEqual([line for line in text.splitlines() if line.startswith("Parallel slices:")],
                     ["Parallel slices: S02, S03"])

  def test_AiRelayBrief_NoSlice_IsNoSlice(self):
    repo = self.project()
    repo.run("add", "Row only", "--id", "S02")
    code, out, err = self.brief(repo, "--json", item="S02")
    self.assertEqual(code, 2, out + err)
    self.assertEqual(json.loads(out)["error"]["code"], "no_slice", err)

  def test_AiRelayBrief_EmptyRequiredSection_Unspecified(self):
    repo = self.project()
    repo.run("edit", "S01", "--section", "Check", "--text", " ")
    code, out, err = self.brief(repo, "--json")
    self.assertEqual(code, 2, out + err)
    self.assertEqual(json.loads(out)["error"]["code"], "unspecified", err)

  def test_AiRelayBrief_PlaceholderFailingTests_Unspecified(self):
    repo = self.project()
    repo.run("edit", "S01", "--section", "Failing tests", "--text", "Written after Q1 and Q2.")
    code, out, err = self.brief(repo, "--json")
    self.assertEqual(code, 2, out + err)
    error = json.loads(out)["error"]
    self.assertEqual(error["code"], "unspecified", err)
    self.assertIn("Failing tests", error["message"])

  def test_AiRelayBrief_UnknownId_NoSuchItem(self):
    repo = self.project()
    code, out, err = self.brief(repo, "--json", item="S99")
    self.assertEqual(code, 2, out + err)
    self.assertEqual(json.loads(out)["error"]["code"], "no_such_item", err)

  def test_AiRelayBrief_BuiltInTemplate_StatesNoGateFailureCount(self):
    repo = self.project()
    text = self.payload(repo)["brief"]
    self.assertNotIn("twice", text)
    self.assertIn("Stop section of `slicer ai relay-orchestrator`", text)

  def test_AiRelayBrief_BuiltInTemplate_StopNamesNoOwnerDecision(self):
    template = " ".join(templates.default("relay-brief.md").split())
    stop = template.split("- Stop and report", 1)[1].split("- Hand back", 1)[0]
    self.assertIn(
      "(repeated gate failures, a wrong specification, a permission denial or no eligible "
      "row) instead of guessing.", stop,
    )
    self.assertNotIn("owner decision", stop)
    self.assertIn(
      "A `blocker` owner question is not a stop: ask it and wait as the Owner questions rule says.",
      stop,
    )

  def test_AiRelayBrief_Rules_NameToolFeedback(self):
    repo = self.project()
    template = " ".join(templates.default("relay-brief.md").split())
    rules = template.split("## Rules", 1)[1]
    brief = " ".join(self.payload(repo)["brief"].split()).split("## Rules", 1)[1]
    for text in (rules, brief):
      self.assertIn(
        "Carry any tool feedback the roles add to their reports into your run report's "
        "`tool feedback` lines, each prefixed with the role, at most 3 in all, as "
        "`slicer ai relay-orchestrator` says. It is advisory: do not gate on it or act on it "
        "in the slice.",
        text,
      )

  def test_AiRelayBrief_Rules_ForbidBackgroundShell(self):
    repo = self.project()
    rules = " ".join(self.payload(repo)["brief"].split()).split("## Rules", 1)[1]
    self.assertIn(
      "You and every role run their own shell commands in the foreground and background none.",
      rules,
    )
    self.assertIn(
      "Run long commands such as the full suite in the foreground with a long timeout.",
      rules,
    )

  def test_AiRelayBrief_MissingProjectTemplate_UsesBuiltIn(self):
    repo = self.project()
    before = self.brief(repo)[1]
    (repo.root / ".slicer" / "templates" / "relay-brief.md").unlink()
    code, out, err = self.brief(repo)
    self.assertEqual(code, 0, out + err)
    self.assertEqual(out, before)

  def test_AiRelayBrief_PlaceholderKeys_MatchTemplateKeys(self):
    repo = self.project()
    state = store.load(repo.root)
    context = {}
    with patch.object(ops.render, "expand", side_effect=lambda text, ctx: context.update(ctx) or text):
      ops.relay_brief(state, "S01", worktree="w", branch="b", run="r", step="1",
                     parallel=[], well_specified=True, split=False)
    self.assertEqual(set(context), set(templates.RELAY_BRIEF_KEYS))

  def test_AiRelayBrief_Contract_UsesLiveMarker(self):
    repo = self.project()
    with patch.object(ai, "contract_line", return_value="relay v1199-test"):
      self.assertEqual(self.payload(repo)["contract"], "relay v1199-test")


class RelayGoldenTests(unittest.TestCase):
  """Pin the CLI bytes of the current contract version independently of the live contract data."""

  def check_golden(self, command, *flags):
    key = "-".join((command, *(flag.lstrip("-") for flag in flags)))
    golden = json.loads((Path(__file__).parent / "fixtures/relay-contract-v13.json").read_text())
    for finish in ("done", "handoff"):
      for matrix in (False, True):
        with self.subTest(finish=finish, matrix=matrix), support.TempRepo() as repo:
          for argv in (("init",), ("config", "implement_finish", finish)):
            code, out, err = repo.run(*argv)
            self.assertEqual((code, err), (0, ""), out)
          if matrix:
            code, out, err = repo.run("relay-roles", "init", "--render")
            self.assertEqual((code, err), (0, ""), out)
          code, out, err = repo.run("ai", command, *flags)
          self.assertEqual((code, err), (0, ""), out)
          self.assertEqual(out, golden[f"{key}-{finish}-{matrix}"])

  def test_AiRelay_Text_UnchangedByteForByte(self):
    self.check_golden("relay")

  def test_AiRelayOrchestrator_Text_UnchangedByteForByte(self):
    self.check_golden("relay-orchestrator")

  def test_AiRelayOrchestratorSession_Text_UnchangedByteForByte(self):
    self.check_golden("relay-orchestrator", "--session")


class RelayApproveLandTests(unittest.TestCase):
  """The outer session's Approve and Land steps (s403) and the human checks recorded at approval."""

  WAIT_APPROVAL = "`slicer relay-run step RUN --step STEP --phase wait --waiting-on approval`"
  NOTE_KIND = "Add `--kind human-check` only when `note_kinds` configures that kind."
  END_RUN = "`slicer relay-run end RUN --outcome pass --close-steps done`"
  LAND = '`slicer land ID --branch BRANCH --note "Describe the verified outcome"`'

  def outer_step(self, number: int) -> str:
    return next(step["text"] for step in ai.relay_contract()["order"] if step["step"] == number)

  def land_steps(self, finish: str = "done") -> list[dict]:
    land = ai.relay_text(finish).split("## Land\n\n", 1)[1].split("\n## ", 1)[0]
    return [
      {"step": int(number), "text": " ".join(body.split())}
      for number, body in re.findall(r"(?m)^(\d+)\. (.*(?:\n {2,}[^\n]+)*)", land)
    ]

  def land_text(self, number: int, finish: str = "done") -> str:
    return next(step["text"] for step in self.land_steps(finish) if step["step"] == number)

  def land_section(self, finish: str = "done") -> str:
    return " ".join(ai.relay_text(finish).split("## Land\n\n", 1)[1].split("\n## ", 1)[0].split())

  def test_RelayOrder_ApproveStep_RecordsApprovalWaitAndOwnerWait(self) -> None:
    step = self.outer_step(5)
    self.assertTrue(step.startswith("Approve"), step)
    for phrase in (
      "Nothing is merged or landed before the owner approves; the only commit before it is the "
      "slice commit the orchestrator's brief allows.",
      "While the owner decides, record the wait on the orchestrator's step with " + self.WAIT_APPROVAL,
      "or with `--waiting-on owner` while the owner answers an owner-needed question from the "
      "report. A `blocker` question the orchestrator asked with `relay-run ask` already holds "
      "its step in that wait.",
      "Do not end the run while it waits: a waiting step never makes its run stale.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, step)

  def test_RelayOrder_ApproveStep_ShowsVerdictTestsDiffStatOwnerFindingsAndHumanChecks(self) -> None:
    step = self.outer_step(5)
    for phrase in (
      "Show the owner the gate verdict, the tests, the diff stat, each owner-needed question, "
      "and each `[HUMAN CHECK]` line of the slice's Check section.",
      "The owner approves, or sends a fix note.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, step)

  def test_RelayOrder_ApproveStep_FixNoteGoesToFixRoundThenApprovesAgain(self) -> None:
    step = self.outer_step(5)
    for phrase in (
      "Record a fix note as a note on the item in the worktree",
      "record `--phase start` on the step to end the wait",
      "resume the orchestrator with the note for a fix round",
      "which is reviewed and gated again before Approve repeats",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, step)

  def test_RelayOrder_ApproveStep_OnApprovalRecordsStartToEndTheWait(self) -> None:
    step = self.outer_step(5)
    self.assertIn(
      "On approval, record `slicer relay-run step RUN --step STEP --phase start` to end the wait.",
      step,
    )
    self.assertLess(step.index("On approval, record"), step.index("Record a fix note"))

  def test_RelayOrder_ApproveStep_FinishAlreadyRan_SetsItemBackToStartedStatus(self) -> None:
    step = self.outer_step(5)
    for phrase in (
      "When the finish step already ran, send the item back to the project's started status with "
      "`slicer set ID --status STATUS --render` (`slicer config started_status` names it) "
      "before the fix round;",
      "after its PASS, the closing note and the finish step run again.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, step)
    # `started_status` is a real config key and `set --status` a real flag.
    self.assertIn("started_status", {f.name for f in dataclasses.fields(config.Config)})

  def test_RelayOrder_EndPointFinishEndsTheRunHere(self) -> None:
    step = self.outer_step(5)
    self.assertIn(
      "Approve, unless the end point is `finish`: end the run there with "
      "`slicer relay-run end RUN --outcome pass --close-steps done`.",
      step,
    )
    self.assertNotIn("Nothing is committed", step)

  def test_RelayOrder_HumanCheck_RecordedAsNoteWarnsAndDoesNotBlock(self) -> None:
    step = self.outer_step(5)
    for phrase in (
      "Record each human check the owner confirms as a note on the item in the worktree with "
      '`slicer note ID --text "Human check: ..." --render`.',
      self.NOTE_KIND,
      "A human check the owner has not confirmed is shown with a warning and does not block landing.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, step)
    note_lines = [
      line for line in ai.relay_text().splitlines() if "Human check:" in line and "slicer note" in line
    ]
    self.assertTrue(note_lines)
    for line in note_lines:
      self.assertIn("--render", line)

  def test_RelayCheck_AfterLandLine_DeferredFromFinishToLandStep6(self) -> None:
    for finish in ("done", "handoff"):
      for label, text in (("relay", ai.relay_text(finish)), ("orchestrator", ai.orchestrator_text(finish))):
        brief = " ".join(text.split("## Every brief\n\n", 1)[1].split("\n## ", 1)[0].split())
        for phrase in (
          "A Check line marked `[AFTER LAND]` needs something main does not have yet, such as "
          "another slice landed.",
          "The implementer and the gate do not run it, the finish step does not wait for it, and "
          "the orchestrator names it on the deviations line as `deferred to land: LINE`.",
          "The outer session shows it at Approve and runs it at Land step 6, after main is merged "
          "in; a failure goes back as a fix round.",
          "With end point `finish` or `commit`, it goes in the report's later notes instead.",
        ):
          with self.subTest(finish=finish, label=label, phrase=phrase):
            self.assertIn(phrase, brief)
            self.assertEqual(" ".join(text.split()).count(phrase), 1)
    approve = self.outer_step(5)
    self.assertIn("`[AFTER LAND]`", approve)
    self.assertIn("`deferred to land:`", approve)
    self.assertIn("runs at Land step 6", approve)
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        step6 = self.land_text(6, finish)
        for phrase in (
          "run each `[AFTER LAND]` line shown at Approve",
          "now that main is merged in",
          "A failure of either goes back to the orchestrator as a fix round.",
        ):
          self.assertIn(phrase, step6)
        self.assertIn("`[AFTER LAND]`", self.land_text(1, finish))
    land = {item["step"]: item["text"] for item in ai.relay_contract()["land"]}
    self.assertIn("`[AFTER LAND]`", land[6])

  def test_RelayOrder_LandStep_FollowsTheLandSection(self) -> None:
    step = self.outer_step(6)
    self.assertTrue(step.startswith("Land"), step)
    for phrase in (
      "when the end point is `commit` or `landed` and the owner approved",
      "follow the Land section",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, step)
    self.assertNotIn("close-steps", step)
    self.assertEqual([item["step"] for item in ai.relay_contract()["order"]], [1, 2, 3, 4, 5, 6])

  def test_RelayLand_Section_SitsBetweenOrderAndSlivers(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        text = ai.relay_text(finish)
        self.assertEqual(text.count("## Land\n\n"), 1)
        self.assertLess(text.index("## Order"), text.index("## Land"))
        self.assertLess(text.index("## Land"), text.index("## Slivers"))

  def test_RelayLand_SlicerRunsNoGit_OuterSessionRunsEachGitStep(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        self.assertIn(
          "slicer runs no git command: the outer session runs the merge, commit, push and "
          "worktree removal itself.",
          self.land_section(finish),
        )

  def test_RelayLand_Steps_AreInTheRelayLandingOrder(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        steps = self.land_steps(finish)
        self.assertEqual([step["step"] for step in steps], list(range(1, 11)))
        for number, phrase in (
          (1, "Rerun the slice's Check commands in the worktree, except `[AFTER LAND]` lines"),
          (2, "Commit on the slice branch"),
          (3, "When main moved, merge main into the slice branch in the worktree"),
          (4, "Run `slicer render` in the worktree and commit any rewritten render files."),
          (5, "Run `slicer check`"),
          (6, "Rerun the full suite on the merged branch, then run each `[AFTER LAND]` line"),
          (7, "`git merge --ff-only BRANCH`"),
          (8, self.END_RUN),
          (9, self.LAND),
          (10, "push only when the owner authorizes it"),
        ):
          self.assertIn(phrase, self.land_text(number, finish))

  def test_RelayLand_Commit_CarriesHumanCheckNotesAndLaterNotes(self) -> None:
    text = self.land_text(2)
    for phrase in (
      "Commit on the slice branch what the worktree still holds: the human-check notes, and the "
      "finish step's state when the orchestrator did not commit it.",
      "Then file the report's later notes as one more commit on the slice branch.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, text)

  def test_RelayLand_MergeMain_UsesMergeDriversAndRebaselinesGoldens(self) -> None:
    text = self.land_text(3)
    for phrase in (
      "slicer's merge drivers (`slicer setup-git` configures them)",
      "a conflict a driver leaves goes to the owner",
      "A merge can make a golden stale: rebaseline it and commit the result.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, text)

  def test_RelayLand_CheckAndSuite_RepeatAfterDrift(self) -> None:
    self.assertIn("exit 1 means drift: fix it, then render and check again", self.land_text(5))
    self.assertIn("A failure of either goes back to the orchestrator as a fix round.", self.land_text(6))

  def test_RelayLand_FfOnly_IsTheContractDefault(self) -> None:
    text = self.land_text(7)
    for phrase in (
      "On main, merge the branch with `git merge --ff-only BRANCH`",
      "ff-only is the contract's default",
      "When main moved after step 3, go back to Land step 3.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, text)
    self.assertNotIn("--no-ff", self.land_section())

  def test_RelayLand_EndRun_ComesBeforeSlicerLand(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        section = self.land_section(finish)
        self.assertLess(section.index(self.END_RUN), section.index(self.LAND))
        end_text = self.land_text(8, finish)
        self.assertIn("before the `land` command", end_text)
        self.assertIn("refuses (`run_active`) while a run on the slice is not ended", end_text)

  def test_RelayLand_SlicerLand_NamesItsRefusalsAndPrintedCommands(self) -> None:
    text = self.land_text(9)
    for phrase in (
      "On main, run " + self.LAND,
      "It refuses (`not_merged`) unless the branch tip is reachable from HEAD.",
      "It marks the slice done, renders and checks, and prints the git commands left.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, text)

  def test_RelayLand_Finish_CommitPushOnlyWhenAuthorizedThenRemoveWorktreeAndBranch(self) -> None:
    text = self.land_text(10)
    for phrase in (
      "Commit `.slicer` on main with the command `land` printed",
      "push only when the owner authorizes it",
      "then remove the worktree and the branch with the commands `land` printed.",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, text)
    self.assertLess(text.index("push only"), text.index("remove the worktree"))

  def test_RelayLand_Intro_EndPointCommitStopsAfterCommit(self) -> None:
    section = self.land_section()
    self.assertIn(
      "The end point `commit` stops after step 2 and then ends the run as in step 8; "
      "`landed` runs every step.",
      section,
    )

  def test_RelayRecord_EndRun_AtTheEndPointNeverWhileAStepWaits(self) -> None:
    flat = " ".join(ai.relay_text().split())
    for phrase in (
      "End the run when its end point is reached, or when the relay or the owner stops it, with "
      "`slicer relay-run end RUN --outcome pass --close-steps done` (or `--outcome fail` or "
      "`stopped`, and `--close-steps fail` when the steps failed).",
      "For `landed`, that is after the ff-only merge and before the `land` command; see Land. "
      "For `commit`, after the commit on the slice branch.",
      "Never end a run while a step waits for the owner or for approval.",
    ):
      with self.subTest(phrase=phrase):
        self.assertEqual(flat.count(phrase), 1)
    self.assertNotIn("After the finish step, or when the relay stops, end the run", flat)

  def test_RelayRoles_OuterSession_LandsOnlyAfterApproval(self) -> None:
    roles_section = " ".join(ai.relay_text().split("## Roles", 1)[1].split("## Setup", 1)[0].split())
    self.assertIn("lands branches one at a time when the owner authorizes it", roles_section)

  def test_OrchestratorText_HasNoApproveOrLandSteps(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        text = " ".join(ai.orchestrator_text(finish).split())
        self.assertNotIn("## Land", text)
        for token in ("ff-only", "--waiting-on", "[HUMAN CHECK]", "slicer land"):
          self.assertNotIn(token, text)
        steps = ai.relay_contract(orchestrator=True)["order"]
        self.assertEqual([step["step"] for step in steps], [1, 2, 3, 4])

  def test_AiRelay_Json_LandFollowsOrderAndMatchesTheText(self) -> None:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      self.assertEqual(repo.run("init")[0], 0)
      code, out, err = repo.run("ai", "relay", "--json")
      self.assertEqual((code, err), (0, ""))
      payload = json.loads(out)
      self.assertEqual(
        list(payload),
        ["contract", "pinned", "check_command", "relay", "setup", "order", "land", "report", "outcomes", "stop", "changes",
      "roles", "gate", "finding_kinds", "conformance", "tool_feedback"],
      )
      self.assertEqual(payload["land"], self.land_steps())
      self.assertEqual(list(payload["land"][0]), ["step", "text"])
      code, out, err = repo.run("ai", "relay-orchestrator", "--json")
      self.assertEqual((code, err), (0, ""))
      self.assertNotIn("land", json.loads(out))
      code, out, err = repo.run("ai", "relay", "--json", "--lean")
      self.assertEqual(json.loads(out)["land"], payload["land"])

  def test_RelayLand_Commands_NamedInFullAndAcceptedByTheParser(self) -> None:
    flat = " ".join(ai.relay_text().split())
    parser = cli.build_parser()
    for command in (
      self.WAIT_APPROVAL, self.END_RUN, self.LAND, "`slicer render`", "`slicer check`",
      "`slicer setup-git`",
    ):
      with self.subTest(command=command):
        self.assertIn(command, flat)
        parser.parse_args(shlex.split(command.strip("`"))[1:])

  def test_RelayContract_ApproveAndLand_NameNoProject(self) -> None:
    self.assertEqual(ai.RELAY_CONTRACT, 13)
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        flat = " ".join(ai.relay_text(finish).split())
        self.assertTrue(flat.startswith("Contract: relay v13"))
        for token in ("ork", "adj", "s118", "s119", "landing.in-ork"):
          self.assertNotRegex(flat.casefold(), r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])")
        if finish == "handoff":
          self.assertNotIn("slicer done", flat)
          self.assertNotIn("run done", flat.casefold())


class RelayLandingDocsTests(unittest.TestCase):
  """docs/landing.md puts the relay flow beside the manual one (s403)."""

  def landing(self) -> str:
    return (Path(__file__).resolve().parents[1] / "docs" / "landing.md").read_text(encoding="utf-8")

  def test_LandingDocs_RelayFlow_FfOnlyDefaultBesideManualNoFf(self) -> None:
    text = " ".join(self.landing().split())
    self.assertIn("## Landing a relay slice", self.landing())
    for phrase in (
      "`git merge --ff-only feature/<id>-<slug>`",
      "ff-only is the relay default",
      "`--no-ff` stays valid for the manual flow above",
      "slicer runs no git command",
      "`slicer relay-run end RUN --outcome pass --close-steps done`, before `slicer land`",
      "`relay-run step RUN --step STEP --phase wait --waiting-on approval`",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, text)

  def test_LandingDocs_RelayFlow_EndPointsEndTheRunAndOnlyBriefedCommitBeforeApproval(self) -> None:
    text = " ".join(self.landing().split())
    for phrase in (
      "`commit` stops after step 2 and then ends the run as in step 8",
      "With the end point `finish`, the run ends at the finish step with `relay-run end`",
      "Before anything is merged or landed, the owner approves; the only commit before that is the slice "
      "commit the orchestrator's brief allows.",
      "Commit on the slice branch what the worktree still holds: the human-check notes, and the finish "
      "step's state when the orchestrator did not commit it.",
      "On approval, the outer session records `relay-run step RUN --step STEP --phase start` to end the wait.",
      "`slicer config started_status` names it",
      "go back to Land step 3",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, text)
    self.assertNotIn("before anything is committed", text)

  def test_AgentsDocs_And_WorkingWithAgents_ApprovalMatchesTheContract(self) -> None:
    docs = Path(__file__).resolve().parents[1] / "docs"
    agents = " ".join((docs / "agents.md").read_text(encoding="utf-8").split())
    working = " ".join((docs / "working-with-agents.md").read_text(encoding="utf-8").split())
    self.assertIn("before anything is merged or landed (the only commit before it is the slice commit", agents)
    self.assertIn("goes back to `started_status`", agents)
    self.assertIn("before anything is merged or landed (the orchestrator's own slice commit comes before it)", working)
    self.assertIn("lands, as far as your end point allows, in the order of", working)
    self.assertNotIn("before anything is committed or landed", agents + working)

  def test_LandingDocs_ManualFlow_StillMergesNoFf(self) -> None:
    text = self.landing()
    self.assertIn("merge into `main` with `git merge --no-ff`", " ".join(text.split()))
    self.assertIn("A failed review is `slicer reject <ID>", text)

  def test_LandingDocs_RelayFlow_HumanChecksWarnAndDoNotBlock(self) -> None:
    text = " ".join(self.landing().split())
    for phrase in (
      "`[HUMAN CHECK]`",
      "`--kind human-check`",
      "`note_kinds`",
      "does not block landing",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, text)


class RelayOwnerQuestionContractTests(unittest.TestCase):
  """The contract text for an owner question that waits in the ledger (s396). It is part of
  the v9 bundle that s397 numbers."""

  ASK = (
    "`slicer relay-run ask RUN --step STEP --title TITLE --option LABEL:SUMMARY "
    "--option LABEL:SUMMARY --recommend LABEL --blocker --key AREA.TOPIC --reasoning TEXT`"
  )
  ANSWER = "`slicer relay-run answer RUN QUESTION_ID --option LABEL --why TEXT --by NAME`"
  ANSWER_TEXT = "`slicer relay-run answer RUN QUESTION_ID --text TEXT`"
  GET = "`slicer relay-run answer RUN QUESTION_ID --get`"
  WAITING = "`waiting on: owner QUESTION_ID`"

  def rule(self, finish: str, name: str) -> str:
    rules = ai.orchestrator_text(finish).split("## Rules\n\n", 1)[1].split("\n## ", 1)[0]
    bullet = next((b for b in rules.split("\n- ") if b.lstrip("- ").startswith(name)), "")
    self.assertTrue(bullet, f"no rule starting {name!r}")
    return " ".join(bullet.split())

  def outer_step(self, number: int) -> str:
    return next(step["text"] for step in ai.relay_contract()["order"] if step["step"] == number)

  def test_OrchestratorRules_OwnerQuestions_AskWaitAndResumeOnTheAnswer(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        rule = self.rule(finish, "Owner questions")
        for phrase in (
          "an owner decision marked `blocker` that you cannot go on without is asked in the ledger",
          self.ASK,
          "STEP is your own step id",
          "the fields are those of the run report's `owner needed` line",
          "End your turn with the last line " + self.WAITING,
          "The outer session records the answer with "
          "`slicer relay-run answer RUN QUESTION_ID --option LABEL` (or `--text TEXT`) and resumes you with it",
          "to read it again, run " + self.GET,
          "Do not poll the ledger for the answer",
        ):
          self.assertIn(phrase, rule)
        self.assertNotIn("stays in the run report", rule)

  def test_OrchestratorRules_NonBlockerQuestion_AskedAsItArisesAndReadBeforeFinish(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        rule = self.rule(finish, "Owner questions")
        for phrase in (
          "Ask an owner question that does not block as soon as it arises, with the same "
          "command without `--blocker`.",
          "It records the question and leaves your step running: do not end your turn or "
          "wait for it.",
          "Before the closing note and the finish step, read each with " + self.GET + ";",
          "an answer that changes the slice goes to the implementer as a fix round first.",
          "A question still open then goes on the report's owner-needed line.",
        ):
          self.assertIn(phrase, rule)

  def test_RelayOrder_NonBlockerQuestion_AnsweredInLedgerWhileRunGoesOn(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        order = " ".join(ai.relay_text(finish).split("## Order", 1)[1].split("\n## ", 1)[0].split())
        self.assertIn(
          "While the run goes on, the owner, or a dashboard that reads the ledger, may answer a "
          "non-blocker question with `relay-run answer`; the outer session does so only when its "
          "harness leaves it free while the orchestrator runs.",
          order,
        )

  def test_OrchestratorRules_StopForBlocker_AsksUnlessItCannotWait(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        rule = self.rule(finish, "Stop and return without asking the owner")
        for phrase in (
          "A `blocker` is not a stop: wait for the answer as above, and return OUTCOME stopped "
          "only when you cannot wait for it",
        ):
          self.assertIn(phrase, self.rule(finish, "Owner questions"))
        self.assertTrue(
          rule.startswith(
            "Stop and return without asking the owner when a stop condition in Stop holds, with "
            "OUTCOME stopped. An `owner` finding"
          ),
          rule,
        )
        self.assertNotIn("blocker` owner finding stops", rule)
        self.assertNotIn("an owner decision marked `blocker` is needed", rule)

  def test_OrchestratorRules_Waiting_NamesTheOwnerHandBack(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        rule = self.rule(finish, "Waiting")
        self.assertIn("`waiting on: ROLE AGENT-ID`", rule)
        self.assertIn(
          "When you wait for the owner's answer to a question you asked, it is "
          "`waiting on: owner QUESTION_ID`.", rule,
        )

  def test_OrchestratorRules_OwnerAnswers_CoverAnAnswerToItsOwnQuestion(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        rule = self.rule(finish, "Owner answers")
        self.assertIn("an answer the outer session pastes in on resume is the owner's", rule)
        self.assertIn("That includes the answer to a question you asked with `relay-run ask`.", rule)

  def test_RelayOrder_Step3_OwnerHandBackIsAWaitTheOuterSessionAnswers(self) -> None:
    step = self.outer_step(3)
    for phrase in (
      "A hand-back whose last line is " + self.WAITING + " is a wait for the owner",
      "a question the orchestrator asked with `relay-run ask`",
      "`slicer relay-run list RUN` shows the question",
      "record the answer with " + self.ANSWER,
      "(" + self.ANSWER_TEXT + " for a free-text answer)",
      "If the question is already answered (a dashboard recorded it), read it with " + self.GET
      + " and resume the orchestrator with it.",
      "which ends the step's owner wait",
      "then record the note as above and resume the orchestrator with the answer pasted in",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, step)
    self.assertIn("An owner answer given while the run waits goes in a note on the item in the worktree", step)

  def test_RelayOrder_Step4_DoesNotStopAnOrchestratorThatWaitsOnTheOwner(self) -> None:
    step = self.outer_step(4)
    self.assertIn("names no running role and no unanswered owner question", step)
    self.assertIn("a question whose answer the orchestrator was already resumed with", step)
    self.assertNotIn("has already answered", step)

  def test_RelayOrder_OwnerAnswersParagraph_RecordsTheAnswerInTheLedgerToo(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        order = " ".join(ai.relay_text(finish).split("## Order", 1)[1].split("\n## ", 1)[0].split())
        # The ledger answer is recorded by step 3, once; the paragraph does not repeat it.
        self.assertNotIn("the outer session also records the answer in the ledger", order)
        self.assertEqual(order.count(self.ANSWER), 1)
        step3 = " ".join(next(
          step["text"] for step in ai.relay_contract(finish)["order"] if step["step"] == 3
        ).split())
        self.assertIn(self.ANSWER, step3)

  def test_RelayConformance_BlockerWait_NamesTheAskWaitResumeObligation(self) -> None:
    for command in ("relay", "relay-orchestrator"):
      with self.subTest(command=command):
        items = {
          item["key"]: item["text"]
          for item in ai.relay_contract(orchestrator=command != "relay")["conformance"]
        }
        self.assertIn("do not ask the owner", items["stop_rules"])
        self.assertNotIn("exception", items["stop_rules"])
        for phrase in (
          "Wait for the answer to a `blocker` owner question instead of stopping",
          "record it with `relay-run ask`",
          "ends its turn with `waiting on: owner QUESTION_ID`",
          "goes on only from the answer the outer session records and resumes it with",
        ):
          self.assertIn(phrase, items["blocker_wait"])

  def test_RelayContract_Commands_AreNamedInFullAndAcceptedByTheParser(self) -> None:
    parser = cli._cached_parser()
    texts = {
      "orchestrator": " ".join(ai.orchestrator_text().split()),
      "relay": " ".join(ai.relay_text().split()),
    }
    wanted = {
      "orchestrator": (self.ASK, self.GET, "`slicer relay-run answer RUN QUESTION_ID --option LABEL`"),
      "relay": (self.ANSWER, self.ANSWER_TEXT, "`slicer relay-run list RUN`"),
    }
    for label, commands in wanted.items():
      for command in commands:
        with self.subTest(label=label, command=command):
          self.assertIn(command, texts[label])
          argv = shlex.split(command.strip("`"))[1:]
          parser.parse_args(argv)
          self.assertEqual(cli_common._unknown_flags(parser, argv), [])

  def test_RelayContract_Bundle_IsV13WithItsChangeEntry(self) -> None:
    self.assertEqual(ai.RELAY_CONTRACT, 13)
    self.assertEqual([version for version, _ in ai.RELAY_CHANGES], [5, 6, 7, 8, 9, 10, 11, 12, 13])
    self.assertEqual(ai.contract_line(), "relay v13")

  def test_RelayContract_OwnerQuestion_NamesNoProject(self) -> None:
    for text in (ai.relay_text(), ai.orchestrator_text()):
      flat = " ".join(text.split()).replace(TOOL_FEEDBACK_TOOLS, "").casefold()
      for token in ("ork", "adj 165"):
        self.assertNotRegex(flat, r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])")


class RelayV11Tests(unittest.TestCase):
  """The v11 contract (s424): one set of rules with each rule stated once, keyed stop rules,
  a gate role, no severity scale, a fallback that covers an error exit, no agent type."""

  def texts(self):
    """Every contract text in each finish mode, as (label, flattened text)."""
    for finish in ("done", "handoff"):
      yield f"relay-{finish}", " ".join(ai.relay_text(finish).split())
      yield f"orchestrator-{finish}", " ".join(ai.orchestrator_text(finish).split())
      yield f"session-{finish}", " ".join(ai.orchestrator_text(finish, session=True).split())

  def raw_texts(self):
    for finish in ("done", "handoff"):
      yield f"relay-{finish}", ai.relay_text(finish)
      yield f"orchestrator-{finish}", ai.orchestrator_text(finish)
      yield f"session-{finish}", ai.orchestrator_text(finish, session=True)

  def payload(self, command: str, *extra: str) -> dict:
    with support.TempRepo() as repo, support.isolated_discovery(repo.root):
      self.assertEqual(repo.run("init")[0], 0)
      code, out, err = repo.run("ai", command, "--json", *extra)
      self.assertEqual((code, err), (0, ""), out)
      return json.loads(out)

  def section(self, text: str, heading: str) -> str:
    return text.split(f"\n## {heading}\n\n", 1)[1].split("\n## ", 1)[0]

  def test_AiRelay_Json_StopHasKeysAndNoBlockerWait(self) -> None:
    for command, extra in (("relay", ()), ("relay-orchestrator", ()), ("relay-orchestrator", ("--session",))):
      with self.subTest(command=command, extra=extra):
        stop = self.payload(command, *extra)["stop"]
        self.assertEqual(
          [item["key"] for item in stop],
          ["gate_fail_3", "spec_wrong", "permission_denied", "no_eligible_row"],
        )
        for item in stop:
          self.assertEqual(list(item), ["key", "text"])
          self.assertEqual(item["text"], " ".join(item["text"].split()))
          self.assertNotIn("blocker", item["text"])
          self.assertNotIn("owner decision", item["text"])
          self.assertNotIn("relay-run ask", item["text"])
    for label, flat in self.texts():
      with self.subTest(label=label):
        self.assertNotIn("an owner decision marked `blocker` is needed", flat)

  def test_AiRelay_Json_RolesCarryGate(self) -> None:
    roles_json = self.payload("relay")["roles"]
    gate = [item for item in roles_json if item["role"] == "gate"]
    self.assertEqual(len(gate), 1)
    self.assertEqual(gate[0]["ledger_role"], "gate")
    self.assertEqual(list(gate[0]), ["role", "text", "ledger_role"])
    self.assertIn("gate", [role for role in roles.LEDGER_ROLE_NAMES])
    # The gate's paragraph is in the Roles section, in the order the JSON lists it.
    prose = " ".join(self.section(ai.relay_text(), "Roles").split())
    self.assertIn(gate[0]["text"], prose)
    self.assertEqual(self.payload("relay", "--lean")["roles"], roles_json)

  def test_AiRelay_Text_StatesEachRuleOnce(self) -> None:
    for label, flat in self.texts():
      with self.subTest(label=label):
        # The foreground rule for a role's own shell commands lives in Every brief only.
        self.assertEqual(flat.count("backgrounds none"), 1, "shell commands in the foreground")
        self.assertEqual(flat.count("long commands such as the full suite"), 1, "long commands")
        # Owner-answer routing: the ledger command and the note command each appear once.
        self.assertEqual(
          flat.count("`slicer relay-run answer RUN QUESTION_ID --option LABEL"), 1, "ledger answer",
        )
        if not label.startswith("orchestrator"):
          self.assertEqual(flat.count('"Owner answer: ..."'), 1, "owner answer note")
        # The final report is sent once, said once.
        self.assertEqual(flat.count("Send it once"), 1, "report once")
        self.assertNotIn("Send the final run report once", flat)
        # Reviewer independence is stated once; the matrix rule is the other statement.
        self.assertEqual(flat.count("wrote code"), 1, "reviewer independence")
        # What a FAIL does is stated in Gate only; the gate's role text points there.
        self.assertEqual(
          len(re.findall(r"FAIL (?:goes )?back to the implementer", flat)), 1, "FAIL routing",
        )

  def test_AiRelay_Text_WaitingRuleIsAShortList(self) -> None:
    for finish in ("done", "handoff"):
      for session in (False, True):
        with self.subTest(finish=finish, session=session):
          rules = ai.orchestrator_text(finish, session=session).split("## Rules\n\n", 1)[1]
          rules = rules.split("\n## ", 1)[0]
          waiting = next(b for b in rules.split("\n- ") if b.lstrip("- ").startswith("Waiting"))
          items = [line for line in waiting.splitlines() if line.startswith("  - ")]
          # The one-slice rule has five points after its lead (background-only harness, the
          # interim hand-back, `waiting on:`, a role that reports early, the run report); the
          # session has no hand-back, so it has three.
          self.assertEqual(len(items), 3 if session else 5)
          for line in waiting.splitlines():
            self.assertLessEqual(len(line), 88)
          # No sentence of the old paragraph repeats a rule that Every brief or Conformance owns.
          self.assertNotIn("backgrounds none", waiting)
          self.assertNotIn("Every role brief says", waiting)

  def test_AiRelay_Gate_EveryFixFindingBlocks(self) -> None:
    for command in ("relay", "relay-orchestrator"):
      with self.subTest(command=command):
        criteria = self.payload(command)["gate"]["criteria"]
        self.assertIn("no `fix` finding", criteria)
        self.assertNotIn("severity", " ".join(criteria))
    for label, flat in self.texts():
      with self.subTest(label=label):
        self.assertNotIn("severity", flat)
        self.assertNotIn("medium", flat)
        self.assertIn("A `fix` finding fails the gate: tag a minor item `later` instead.", flat)

  def test_AiRelay_Fallback_CoversErrorExit(self) -> None:
    for label, raw in self.raw_texts():
      with self.subTest(label=label):
        stop = " ".join(self.section(raw, "Stop").split())
        for phrase in (
          "A role's round that ends in a rate limit, out of credits or an error exit of the "
          "agent process",
          "A gate FAIL, a wrong spec or a permission denial is not an error exit",
          "on a rate limit or an error exit take the plain next matching row",
          "on out of credits skip later rows on the same vendor",
          "With no eligible row left (a project with no role matrix has none), or on any other "
          "failure, stop.",
        ):
          self.assertIn(phrase, stop)
        self.assertIn("or on any other failure, stop.", stop)
        conformance = " ".join(self.section(raw, "Conformance").split())
        self.assertIn("or an error exit of the agent process", conformance)
        self.assertIn(
          "With no eligible row left, or on any other failure, stop as Stop says.", conformance,
        )
    for command in ("relay", "relay-orchestrator"):
      with self.subTest(command=command):
        keys = [item["key"] for item in self.payload(command)["conformance"]]
        self.assertIn("role_fallback", keys)
        self.assertNotIn("vendor_limit", keys)
        stop = {item["key"]: item["text"] for item in self.payload(command)["stop"]}
        self.assertIn("error exit", stop["no_eligible_row"])
        self.assertIn("no role matrix", stop["no_eligible_row"])

  def test_AiRelay_Text_NoAgentTypeOrAgentsRepo(self) -> None:
    for label, flat in self.texts():
      with self.subTest(label=label):
        self.assertNotIn("agent type", flat)
        self.assertNotIn("Expects", flat)
        self.assertNotIn("agents repo", flat)
        self.assertNotIn("where the harness has one", flat)
    setup = " ".join(self.section(ai.relay_text(), "Setup").split())
    self.assertIn("runs as a general-purpose agent briefed with `slicer ai relay-orchestrator`", setup)
    source = Path(ai.__file__).read_text()
    self.assertNotIn("Expects:", source)
    self.assertNotIn("agents repo", source)

  def test_AiRelay_Contract_HasV11ChangeEntry(self) -> None:
    self.assertEqual(ai.RELAY_CONTRACT, 13)
    for label, text in (
      ("relay", ai.relay_text()), ("orchestrator", ai.orchestrator_text()),
      ("session", ai.orchestrator_text(session=True)),
    ):
      with self.subTest(label=label):
        self.assertTrue(text.startswith("Contract: relay v13\n"))
    entry = dict(ai.RELAY_CHANGES)[11]
    self.assertEqual([v for v, _ in ai.RELAY_CHANGES], [5, 6, 7, 8, 9, 10, 11, 12, 13])
    self.assertNotIn("\n", entry)
    for phrase in (
      "the read-only ones included, uses absolute paths and `git -C` and never `cd`",
      "the orchestrator resumes a headless role in the slice worktree",
      "the implementer checks its own diff",
      "gate round is closed with `--verdict pass` or `--verdict fail`",
      "`slicer ai relay-orchestrator --session`",
      "small fix round is checked and gated in one pass by the read-only role that raised its findings",
      "a non-blocker owner question is asked in the ledger as it arises",
      "`[AFTER LAND]`",
      "clean merge of main is regated by the one-pass small-fix check",
      "the session variant takes the same non-blocker question rule",
      "a heartbeat on a waiting step ends its wait",
      "`blocker` owner question is a wait, not a stop",
      "`fix` finding fails the gate",
      "error exit of the agent process falls back like a vendor limit",
      "`roles` carries the gate",
      "`stop` rules carry keys",
      "orchestrator always runs as a general-purpose agent",
      "the owner may choose the session variant at Setup",
      "an unmatched orchestrator means the outer session orchestrates",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, entry)
    payload = self.payload("relay")
    self.assertEqual(payload["contract"], "relay v13")
    self.assertIn({"version": 11, "text": entry}, payload["changes"])

  def test_RelayContract_Version_Is13AndChangeIsRecorded(self) -> None:
    self.assertEqual(ai.RELAY_CONTRACT, 13)
    self.assertEqual(ai.contract_line(), "relay v13")
    for label, text in (
      ("relay", ai.relay_text()), ("orchestrator", ai.orchestrator_text()),
      ("session", ai.orchestrator_text(session=True)),
    ):
      with self.subTest(label=label):
        self.assertTrue(text.startswith("Contract: relay v13\n"))
    version, entry = ai.RELAY_CHANGES[-1]
    self.assertEqual(version, 13)
    self.assertNotIn("\n", entry)
    for phrase in (
      "closing note and the finish step",
      "an orchestrator that is a program may run them itself",
      "`Outcome:` line of the implementer's report",
      "the implementer still runs them when the orchestrator is an agent",
      "`finish_runner`",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, entry)
    self.assertEqual(self.payload("relay")["changes"][-1], {"version": 13, "text": entry})

  def test_AiRelay_Contract_HasV12ChangeEntryForToolFeedback(self) -> None:
    entry = dict(ai.RELAY_CHANGES)[12]
    self.assertNotIn("\n", entry)
    for phrase in (
      "`tool feedback` line",
      "before `role_steps`",
      "friction",
      "deterministic-check",
      "at most 3",
      "advisory",
      "`tool_feedback` key",
    ):
      with self.subTest(phrase=phrase):
        self.assertIn(phrase, entry)
    self.assertIn({"version": 12, "text": entry}, self.payload("relay")["changes"])

  def test_AiRelayOrchestratorSession_NonBlockerQuestion_AskedInTheLedgerAndReadBeforeFinish(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        rules = ai.orchestrator_text(finish, session=True).split("## Rules\n\n", 1)[1].split("\n## ", 1)[0]
        bullet = next(b for b in rules.split("\n- ") if b.lstrip("- ").startswith("Owner questions"))
        rule = " ".join(bullet.split())
        for phrase in (
          "put each owner question to the owner in this session",
          "Ask an owner question that does not block in the ledger too, as soon as it arises, "
          "with the same command without `--blocker`.",
          "It records the question and leaves your step running: put it to the owner and go on "
          "without waiting.",
          "Before the closing note and the finish step, read each with "
          "`slicer relay-run answer RUN QUESTION_ID --get`;",
          "an answer that changes the slice goes to the implementer as a fix round first.",
          "A question still open then goes on the report's owner-needed line.",
        ):
          self.assertIn(phrase, rule)

  def test_AiRelayOrchestrator_BlockerIsAWaitNotAStop_InEachVariant(self) -> None:
    for session in (False, True):
      with self.subTest(session=session):
        rules = ai.orchestrator_text(session=session).split("## Rules\n\n", 1)[1].split("\n## ", 1)[0]
        flat = " ".join(rules.split())
        self.assertIn("A `blocker` is not a stop: wait for the answer", flat)
        self.assertEqual(flat.count("A `blocker` owner finding stops the relay"), 0)
        stop = next(b for b in rules.split("\n- ") if b.lstrip("- ").startswith("Stop"))
        self.assertNotIn("blocker` owner finding stops", " ".join(stop.split()))
        self.assertIn("a stop condition in Stop holds", " ".join(stop.split()))

  def test_AiRelayConformance_StopAndBlockerWait_AreTwoObligationsForBothVariants(self) -> None:
    for command in ("relay", "relay-orchestrator"):
      with self.subTest(command=command):
        items = {item["key"]: item["text"] for item in self.payload(command)["conformance"]}
        keys = list(items)
        self.assertEqual(keys.index("blocker_wait"), keys.index("stop_rules") + 1)
        self.assertNotIn("do not ask the owner", items["blocker_wait"])
        self.assertIn("Stop when a stop condition in Stop holds", items["stop_rules"])
        self.assertNotIn("relay-run ask", items["stop_rules"])
        for phrase in (
          "Wait for the answer to a `blocker` owner question instead of stopping",
          "record it with `relay-run ask`",
          "An orchestrator an outer session spawned ends its turn with "
          "`waiting on: owner QUESTION_ID` and goes on only from the answer the outer session "
          "records and resumes it with",
          "a session that orchestrates itself waits for the owner in its own session",
          "Stop with OUTCOME stopped only when the answer cannot be waited for",
        ):
          self.assertIn(phrase, items["blocker_wait"])

  def test_AiRelayOrchestratorSession_VendorLimitNeedsNoOverrideSentence(self) -> None:
    for finish in ("done", "handoff"):
      with self.subTest(finish=finish):
        session = ai.orchestrator_text(finish, session=True)
        rules = session.split("## Rules\n\n", 1)[1].split("\n## ", 1)[0]
        work = next(b for b in rules.split("\n- ") if b.lstrip("- ").startswith("Work only"))
        self.assertNotIn("vendor limit", " ".join(work.split()))
        self.assertNotIn("the owner restarts the session on the next row", " ".join(rules.split()))
        for text in (session, ai.orchestrator_text(finish), ai.relay_text(finish)):
          stop = " ".join(self.section(text, "Stop").split())
          self.assertIn(
            "When the orchestrator's own round ends in a vendor limit or an error exit, the "
            "next matching row takes over from the ledger and the worktree: the outer session "
            "starts a new orchestrator on it, or the owner restarts the session when the "
            "session orchestrates itself.",
            stop,
          )
          # "that way" would follow the catch-all stop and read as including any other failure.
          self.assertNotIn("ends that way", stop)

  def test_AiRelay_Setup_OrchestratorBulletNamesTheSessionChoiceAndTheUnmatchedCase(self) -> None:
    items = {item["key"]: item["text"] for item in ai.relay_contract()["setup"]}
    text = items["orchestrator"]
    for phrase in (
      "the outer session itself (the session variant, `slicer ai relay-orchestrator --session`)",
      "The owner may choose the session variant, also where nesting works",
      "an orchestrator that no matrix row matches, or a project with no matrix, means the outer "
      "session orchestrates",
      "A spawned orchestrator runs as a general-purpose agent briefed with "
      "`slicer ai relay-orchestrator`",
    ):
      self.assertIn(phrase, text)
    roles_text = " ".join(self.section(ai.relay_text(), "Roles").split())
    self.assertIn(
      "The owner may choose the session variant at Setup, and an agent that cannot nest "
      "subagents has no other choice: the outer session is also the orchestrator and follows "
      "`slicer ai relay-orchestrator --session` itself, compacting or starting a fresh session "
      "between slices.",
      roles_text,
    )

  def test_AiRelayBrief_BuiltInRules_HaveANoCdBullet(self) -> None:
    template = " ".join(templates.default("relay-brief.md").split())
    rules = template.split("## Rules", 1)[1]
    self.assertIn("You and every role use absolute paths and `git -C` and never `cd`.", rules)
    self.assertLess(
      rules.index("run their own shell commands in the foreground and background none"),
      rules.index("never `cd`"),
    )
