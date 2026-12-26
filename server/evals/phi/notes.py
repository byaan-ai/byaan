"""Invented clinical notes for measuring PHI masking. No text here comes from a real person or system.

``{NAME}`` style slots are filled from the lists below, so the exact position of every identifier is known.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass

NAMES = """Carlos Mendoza|Fatima Al-Sayed|Siobhan O'Reilly|Tuan Pham|Oluwaseun Adeyemi|Mei-Ling Chen|Gertrude Hoffman
Rajesh Krishnan|Dmitri Volkov|Ngozi Eze|Latoya Jenkins|Bill Young|Grace Hill|Hiroshi Tanaka|Esperanza Ruiz|Will Banks
Yusuf Demir|Annelise de Vries|Tyrone Biggs|Soo-jin Park|Margaret Baker|Homer Price|Leilani Kahale|Zofia Nowak
Abdul Rahman|Peggy Sue Tucker|Bao Tran|Ximena Flores|Dorothy King|Winston Achebe""".replace("\n", "|").split("|")
FIRST = """Carlos|Fatima|Siobhan|Tuan|Seun|Mei|Gertrude|Rajesh|Dmitri|Ngozi|Latoya|Bill|Grace|Hiroshi|Esperanza|Yusuf
Annelise|Tyrone|Margaret|Leilani|Zofia|Abdul|Peggy|Bao|Ximena|Dorothy|Winston|Keisha|Arjun|Ruth""".replace(
    "\n", "|"
).split("|")
ADDRESSES = """118 Willow Creek Road|9 Harbor Ln Apt 4B|2207 N 5th Avenue, Tulsa, OK 74103|640 Old Mill Drive, Dayton, OH
31 Kestrel Court|1450 Peachtree Pl, Atlanta, GA 30309""".replace("\n", "|").split("|")
PHONES = "(555) 234-8871|555-410-2296|+15554102296|555.867.2210|5552348871".split("|")
EMAILS = "cmendoza51@example.com|ruth.k@example.org|bao_tran@example.net".split("|")
DOBS = "7/4/1948|1952-11-30|March 9, 1950|02-17-1944".split("|")

WITH_IDENTIFIERS = """{NAME} seen for 6-week follow up after left TKA. Incision healed, ROM 0-118.
Called {NAME} to review home exercises. No answer, left voicemail.
{FIRST} says the swelling is down and she is sleeping better.
hi this is {first} can i take tylenol before therapy
{first} here. pain is a 7 today and my calf feels tight
Thank you {FIRST}, I will do the heel slides tonight.
Hi {FIRST}, time for your knee exercises. Reply DONE when finished.
Mr. {LAST} ambulated 150 ft with rolling walker, min assist.
Mrs. {LAST} declined ice machine. Educated on DVT signs.
Dr. {LAST} cleared the patient to drive starting next week.
Per {NAME}, RN: dressing changed, no drainage, afebrile.
{LASTFIRST} - pre-op class completed, needs medical clearance.
Pt's wife {FIRST} will be the coach and can be reached at {PHONE}.
Son {FIRST} asked whether his father can stop Eliquis before the dental visit.
New address: {ADDRESS}. Please update the chart and mail the brace there.
Patient moved to {ADDRESS} and wants home PT closer by.
Phone changed to {PHONE}, prefers texts after noon.
Send the exercise sheet to {EMAIL} please.
Verified DOB {DOB} and discussed anesthesia risks.
{NAME}, born {DOB}, reports hip pain 4/10 with stairs.
Interpreter used for {NAME}. Understands NWB status for 2 weeks.
{NAME} and {NAME} both attended the joint class on Tuesday.
Spoke w/ {FIRST} (daughter), she will pick up the oxycodone at Walgreens.
{FIRST} fell on Saturday, denies LOC, bruise on right thigh.
my husband {first} did the exercises but his knee clicked is that ok
this is {first} {last} i need to change my appointment
Ok {first} sounds good see u monday
Patient {NAME} scored 38 on the Oxford Knee Score, up from 22.
Reviewed MRI with {NAME}: medial meniscus tear, Outerbridge grade III.
{FIRST} rated the program 9 out of 10 and would recommend it.
Escalated to {NAME} because of wound redness and temp 101.2.
Transfer from {NAME} at the front desk: patient wants a refund.
Case manager {FIRST} confirmed SNF bed for Thursday.
{NAME} prefers to be called {FIRST}.
Left message with {FIRST} at {PHONE} about the missed visit.""".splitlines()

WITHOUT_IDENTIFIERS = """Positive Thompson test, concern for Achilles rupture. Ordered ultrasound.
Hawkins-Kennedy and Neer signs positive on the right shoulder.
Bankart lesion with Hill-Sachs deformity on imaging.
Bakers cyst noted behind the left knee, no treatment needed.
Phalen and Tinel negative. Finkelstein test positive.
Started Xarelto 10 mg daily, stop Plavix. Continue Lipitor and Synthroid.
Patient takes Humira for Crohn's disease and Lyrica at bedtime.
Implant: Smith & Nephew Journey II, size 5 femur, 11 mm poly.
Uses a DonJoy brace and a Game Ready ice machine.
KOOS JR 54, PROMIS Physical Function 41, VR-12 completed.
Ober test tight on the left, Thomas test normal, Patrick test painful.
Salter-Harris II fracture, treated with a short leg cast.
Pain 3/10 at rest, 6/10 with stairs. Icing helps.
Will continue with quad sets, SLR and heel slides twice a day.
May resume driving in two weeks if off narcotics.
Mark the incision with a pen if redness spreads.
Grace period for the form ends on Friday.
Patient hopes to garden again by summer.
Follow up in 6 weeks with x-rays, sooner if fever above 101.
Medicare Part B covers outpatient physical therapy after the deductible.
Aquacel dressing intact, small shadow of drainage, no odor.
Walked 1,200 steps yesterday, goal is 2,500 by next week.
ROM 5-110, strength 4/5, gait antalgic with single point cane.
Dupuytren contracture of the ring finger, Bouchard nodes present.
Foley removed, voiding well. Hemovac output 40 ml.
Patient went to the ER at St. Mary's hospital for chest pain, ruled out.
The Berg balance score improved from 41 to 48.
Reports numbness over the lateral knee, expected after surgery.
Refilled Percocet 5/325, quantity 20, no refills.
Kocher approach used, Steinmann pin placed without difficulty.
Cobb angle 22 degrees, Risser stage 4.
Text STOP to opt out or HELP for help.
Great job today! You finished 5 of 6 exercises.
can i shower yet or do i have to wait for the staples to come out
my knee is stiff in the morning but better after walking the dog
is it normal to feel clicking when i bend it
Colles fracture healed, start grip strengthening with Theraputty.
Prolia injection due in March, check calcium first.
Epley maneuver relieved the dizziness.
Weight bearing as tolerated, use the walker outside.""".splitlines()

# Written after the rules were final and never used to adjust them.
FINAL_WITH_IDENTIFIERS = """{NAME} returns 3 months after right THA, no groin pain.
Texted {FIRST} the ice and elevation instructions.
good morning its {first} did you get my message about the brace
{FIRST} is worried about the stairs at home, two steps to enter.
Ms. {LAST} reports constipation on narcotics, advised stool softener.
Phoned {NAME} twice, mailbox full.
{LASTFIRST}: labs reviewed, hemoglobin 11.2.
Neighbor {FIRST} drove the patient today because {FIRST} had to work.
Caregiver is {NAME}, phone {PHONE}.
Ship the cane to {ADDRESS} by Friday.
Lives alone at {ADDRESS}, bedroom upstairs.
Reach me on {PHONE} after 3 thanks {first}
Email on file is {EMAIL}, portal invite resent.
Date of birth {DOB} confirmed before the injection.
Dr. {LAST} and Dr. {LAST} reviewed the CT together.
thanks {first} my pain is only a 2 now
Great work, {FIRST}! You are on a five day streak.
Patient asked for {FIRST} from physical therapy by name.
{NAME} was anxious, used breathing exercises, HR down to 82.
I told {first} the cramps started after the new pills
{FIRST} missed Tuesday and will make it up on Thursday.
{NAME} (spouse) signed the consent form.
Seen with resident Dr. {NAME}. Plan: aspirin 81 mg twice daily.
Referred by {NAME} for persistent stiffness, flexion 85.
hey {first} should i ice before or after""".splitlines()

FINAL_WITHOUT_IDENTIFIERS = """Speed test and Yergason test negative, O'Brien test equivocal.
Garden type III femoral neck fracture on x-ray.
Lisfranc injury ruled out, Jones fracture confirmed.
Osgood-Schlatter history as a teenager.
Takes Zoloft, Crestor and Nexium every morning.
Hold Pradaxa two days before the injection.
Schatzker II plateau fracture, Hoffmann sign absent.
Wears Hoka shoes and a Bauerfeind sleeve for walks.
Charcot foot, sees podiatry monthly.
Lysholm 72, Tegner 4, IKDC 61.
Synvisc series finished, little benefit so far.
Harris Hip Score 88, Merle d'Aubigne 16.
Penrose drain pulled, Xeroform applied.
Early morning stiffness lasts 20 minutes.
Patient may shower but should not soak the incision.
Art therapy and chair yoga recommended for mood.
Joy is back in walking, per survey comment.
Insurance denied the CPM machine, appeal sent.
Swelling worse after a long flight from Denver.
do i need antibiotics before my teeth cleaning
the blue exercise band is too hard can i get an easier one
Knee feels unstable going downhill, quad lag 5 degrees.
Gait training on grass, curbs and ramps completed.
Discharge goals met, continue home program three times a week.
Nausea gone since the switch from Norco to Tramadol.""".splitlines()

_SLOT = re.compile(r"\{(\w+)\}")
_TYPES = {"PHONE": "phone", "EMAIL": "email", "DOB": "dob", "ADDRESS": "address"}


@dataclass(frozen=True)
class Identifier:
    start: int
    end: int
    kind: str


@dataclass(frozen=True)
class Note:
    text: str
    identifiers: tuple[Identifier, ...]


def _fill(slot: str, rng: random.Random) -> str:
    name = rng.choice(NAMES)
    last = name.split()[-1]
    options = {
        "NAME": name,
        "LAST": last,
        "last": last.lower(),
        "LASTFIRST": f"{last}, {name.split()[0]}",
        "FIRST": rng.choice(FIRST),
        "first": rng.choice(FIRST).lower(),
        "PHONE": rng.choice(PHONES),
        "EMAIL": rng.choice(EMAILS),
        "DOB": rng.choice(DOBS),
        "ADDRESS": rng.choice(ADDRESSES),
    }
    return options[slot]


def build_notes(seed: int = 7, copies: int = 2, final: bool = True) -> list[Note]:
    """Return the final or tuning notes with the position of every identifier."""
    with_identifiers = FINAL_WITH_IDENTIFIERS if final else WITH_IDENTIFIERS
    without_identifiers = FINAL_WITHOUT_IDENTIFIERS if final else WITHOUT_IDENTIFIERS
    rng = random.Random(seed)
    notes = []
    for template in with_identifiers * copies:
        text, identifiers, last_end = "", [], 0
        for match in _SLOT.finditer(template):
            text += template[last_end : match.start()]
            value, slot = _fill(match[1], rng), match[1]
            kind = _TYPES.get(slot, "name (lowercase)" if slot.islower() else "name")
            identifiers.append(Identifier(len(text), len(text) + len(value), kind))
            text += value
            last_end = match.end()
        notes.append(Note(text + template[last_end:], tuple(identifiers)))
    return notes + [Note(text, ()) for text in without_identifiers]
