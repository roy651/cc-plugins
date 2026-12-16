# Describing a topic on a card so the person can rule on it

Lessons from cards that put decisions to the person, not a template. Read this when a card asks the person to rule on
a problem, and use what fits: a different problem may need a different form, and a status update, a question of fact
or a quick ask needs none of it. "Writing a card" in `SKILL.md` still holds for every card.

## What a topic is

A topic is one problem someone meets and one decision about it. It gets one id (T1, T2…), one row in the
card's tracker, and one decision item. Before writing, answer these questions:

- **Is it one decision?** Two decisions that can be ruled apart are two topics. When one builds on the
  other (B needs A's function), keep them as one topic and say so in the title: "T4 + T5".
- **Who meets the problem?** It can be a person (a user, an operator, an author), a caller (a UI, a client
  service), or a process (a nightly job). Name the one who sees the effect, not the code that causes it.
- **What kind of topic is it?** See "Which form fits" below. Not every topic needs the full form.

## Which form fits

The full form below is for a **decision about behaviour someone can observe**, where the options lead to
different outcomes. Other kinds of topics take less:

| Topic kind | Parts to write |
|---|---|
| A behaviour change to rule on (the full form) | Title, in short, story, trace when it crosses layers, results, where, decision item |
| A question of fact ("is X intended?", "does Y exist?") | The answer, the evidence (file, function, a real value), what follows from it; no options |
| An internal change nobody observes (a refactor, a test gap) | What changes, where, the check that proves it; options only if there is a real choice |
| A question for a third party | What we know, the question, and a draft message ready to send, in a `note` block |
| A ruled topic | Title marked "· ruled X (date)", one line on what the ruling does, and the story kept; the results table and the decision item are closed |
| A status update | Not a topic: it goes in the card's news or transcript |

## The full form

1. **Title.** The symptom in the reader's words, not the fix: "A failed tool call is never judged", not "Add
   an error source".
2. **In short.** One sentence that gives the cause in plain words.
3. **Story table** (two columns: label, text):
   - **Who**: the one who meets it.
   - **Where**: the screen, the call or the chain of components, named as the reader knows them.
   - **When**: the trigger, the action or condition that makes it happen.
   - **Setup**: the real names and values in play: ids, model names, settings, counts.
   - **What they see today**: the message word for word, the number, the status code.
   - **Why**: the mechanism, with the file and function that cause it.
   - **Why it is this way** (optional): what the current design protects. Without it the reader cannot judge
     the cost of loosening it.
4. **Trace table**, when the problem crosses layers or the reader asks "who sends what to whom". One row per
   hop (UI → API → service → external system), one column per case, and each cell holds the value that
   leaves that hop.
5. **Results table.** Rows are cases; the columns are Today and then one per option. Each cell holds what the
   one who meets it observes. The cases to include:
   - the reported case;
   - a neighbour case that must not change, which shows that no option breaks it;
   - a case where the options differ;
   - a case that shows the recommended option's own cost or wrong guess.
6. **Where table.** For each option: what changes in the code, and the repo and file.
7. **Decision item,** as `SKILL.md` describes an item, with the recommendation's cost stated beside it.

## Lessons

- **Real over invented.** Use the names, ids and messages from the actual system. When a value has to be
  made up, say so next to it ("prices made up to show the gap").
- **Verify before writing.** Every fact in Today, Why and Where comes from reading the code or the data in
  this session, cited as file and function. A sub-agent's claim is checked before it goes on a card.
- **Every case earns its row.** A row either separates the options or proves a non-change. Drop rows that
  read the same in every column.
- **No example that needs a second explanation.** Taking an example from a code comment can import context
  the reader lacks. If an example needs its own explanation, use a plainer one.
- **One form across a card's topics,** so the person can compare them side by side. Other cards may need
  another form.
- **Length.** A decision card in this form runs long (about 35 lines for two topics). Accept that for cards
  that wait on a ruling. Once the topic is ruled, shrink it to the ruled form.
- **When the person says they don't follow,** add the missing layer (usually the trace table, or "why it
  is this way") instead of rewording the same layer.
