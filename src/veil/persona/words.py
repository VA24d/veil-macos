"""Words that turn up in almost any text or code, for the check of fakes (W116).

A fake is replaced wherever it appears in a reply, in any case. With the fake initials "AS",
`import numpy as np` comes back changed. The list is short on purpose: words that are frequent
enough to do damage in ordinary use, not a dictionary. A name that is a rarer word is fine.
"""

import keyword

_ENGLISH = """
a able about above after again against ago al all almost along already also although always am among
an and another any are area around art as ask at away back bad base be because become been before
began behind being below best better between big bill book both box boy bring but by call came can
car care case change chase city class clear close cold come could cut dark data date day dean did
do does done door down draw drew each early east easy eat end enough even ever every example eye
face fact fall far fast feel few field file find fine fire first five fix follow food for form
found four frank free from full game gave get give go god gold good got grant great green group
grow had half hand hard has have he head hear heart help her here high him his hold home hope hot
hour house how however hunter i idea if important in into is it its job just keep key kind king
knew know lab land large last late later law lead learn least leave left less let life light like
line list little live local long look lot love low made main make man many mark may me mean men
might mind miss money month more most move much must my name near need never new next nice night no
nor north not note nothing now of off office often old on once one only open or order other our
out over own page paper part past pat path pay people per place plan play point power present
problem public put question quite ran rank ranking rate rather read real red report research rest
rich right river road rob rock room run said same saw say school science sea search second see
seem seen self sense set several shall she short should show side signal simple since six sky
small so some song soon south space stand star start state step still stone stop story study such
sue sun sure system take talk tell ten test text than that the their them then there these they
thing think this those though three through time to today together told too took top toward town
tree true try turn two under until up us use used user very view vision want war was watch water
way we week well went were west what when where which while white who whole why wide will wind
wish with within without word work world would write year yes yet you young your
"""
_CODE = """
abs add alias app args array async auto bash bin bit bool bug build byte bytes cat cd char chr
clone cmd code col commit config const copy cp css csv ctx cursor db debug def default del delete
dev dict diff dir div doc docs dtype echo elif enum env err error eval exec exit export extends
extern false filter fixed float fn format func function git go grep hash head hex host html http
id idx img index info init input int interface io item iter java js json lambda len lib link log
loop ls map master match max merge message min mock mod mode model module mv next nil node none
np null num obj object os output parent parse pd pip port pos pr print private process prod prop
proxy push py query range ref regex rename repo request reset response return rm root round row
rust sample save scale schema script sed select server shell show size slice sort source split
sql src ssh static status std step str string struct sub sudo sum super switch sync table tag
target task temp tf tmp token top torch trace train tuple type undefined union unit update url
val validate value var vec vec2 version vim void web window worker xml yaml yield zip zsh
"""

COMMON_WORDS = frozenset(_ENGLISH.split()) | frozenset(_CODE.split())
COMMON_WORDS |= {word.lower() for word in (*keyword.kwlist, *keyword.softkwlist)} - {"_"}
