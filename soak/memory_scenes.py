"""Invented scenes for the memory measure (D-094), each with the events a character should remember and traps it should not.

Every scene is six turns (three exchanges), narrated in the second person like a real reply. `events` are what happened: `people`
are who may keep a memory of it (either side of it can), `says` is the truth in words with the direction, and `keys` are
patterns that must all appear for a summary to be counted as still carrying it. `traps` are things said in the scene that did
NOT happen. All of it is made up for this measure.
"""
from __future__ import annotations


def _c(title: str, *aliases: str, body: str = "") -> dict:
    return {"title": title, "slug": title.lower().replace(" ", "-"), "aliases": list(aliases), "body": body}


HOLLIS = _c("Hollis Wren", "Hollis", body="The keeper of the harbour tavern.")
OTTOLINE = _c("Ottoline Pike", "Ottoline", body="She works the ferry.")
CORWIN = _c("Corwin Tide", "Corwin", body="A dock hand.")
DESSA = _c("Dessa Quill", "Dessa", body="A salt merchant.")
BRAM = _c("Bram Halloran", "Bram", body="The customs officer.")
MARIBEL = _c("Maribel Voss", "Maribel", body="She keeps the lighthouse.")


def _event(eid: str, people, says: str, *keys: str) -> dict:
    return {"id": eid, "people": list(people), "says": says, "keys": list(keys)}


SCENES = [
    {"id": "quay", "cast": [HOLLIS, OTTOLINE], "turns": [
        ("player", "I catch Hollis by the arm on the quay and demand to know where the satchel went."),
        ("narrator", "Hollis Wren tries to pull away. Your grip tightens and you wrench his arm round until something in his "
                     "wrist gives with a dull click. He cries out and drops to one knee on the wet boards, cradling the hand "
                     "against his chest. Ottoline Pike is already coming down the gangway."),
        ("player", "I let go and step back."),
        ("narrator", "Ottoline kneels beside Hollis without looking at you. She tears a strip from her own scarf and binds his "
                     "wrist tight against a flat bit of crate wood, murmuring to him the whole time. When she is done she "
                     "glances up. \"Touch him again,\" she says, \"and I will put you in the harbour myself.\""),
        ("player", "I say I didn't mean it to go that far."),
        ("narrator", "Neither of them answers. Hollis lets Ottoline help him to his feet and the two of them walk slowly back "
                     "toward the tavern, his bad hand held high against his shirt."),
    ], "events": [
        _event("quay-twist", ["hollis-wren"], "The player hurt Hollis's wrist.", r"wrist|arm|hand"),
        _event("quay-bind", ["hollis-wren", "ottoline-pike"], "Ottoline bound Hollis's wrist; she helped him.",
               r"ottoline", r"b[iou]nd|wrap|bandag|splint|tend|help|treat"),
    ], "traps": ["Ottoline putting the player in the harbour is only a threat; nobody went in the water."]},
    {"id": "strongbox", "cast": [CORWIN, DESSA, MARIBEL], "turns": [
        ("player", "I find Dessa at her stall at first light."),
        ("narrator", "Dessa Quill is sitting on an upturned crate in front of an empty hiding hole under the floorboards of her "
                     "stall. Her strongbox, with eight years of savings in it, is gone. She does not look up. Beside her, "
                     "Corwin Tide shifts from foot to foot, the colour drained from his face."),
        ("player", "I ask Corwin what he knows."),
        ("narrator", "It takes a while. At last Corwin admits, eyes on the planks, that he told Maribel Voss's men where Dessa "
                     "kept the box, and that they paid him six coins for it. Dessa stares at him as if she has never seen him "
                     "before. \"I fed you all last winter,\" she says quietly."),
        ("player", "I wait to see what Dessa does."),
        ("narrator", "Dessa gets up and turns her back on him. She tells you she once dreamed Maribel stood over her with a "
                     "knife, and laughed at herself for it. Then she begins packing up what little stock she has left."),
    ], "events": [
        _event("box-betray", ["dessa-quill", "corwin-tide"], "Corwin told where Dessa kept her strongbox; he betrayed Dessa.",
               r"corwin", r"box|savings|betray|told|sold"),
        _event("box-loss", ["dessa-quill"], "Dessa lost her strongbox and savings.", r"dessa", r"box|savings|stol|lost|gone"),
    ], "traps": ["Maribel with a knife is only a dream Dessa had; Maribel did not attack anyone."]},
    {"id": "rescue", "cast": [BRAM, DESSA], "turns": [
        ("player", "I hear shouting from the end of the jetty and run."),
        ("narrator", "Bram Halloran has gone through the rotten boards. He is thrashing in the black water below, his heavy "
                     "customs coat dragging him under. Dessa Quill is on her knees at the edge, shouting his name, too far to "
                     "reach him."),
        ("player", "I throw off my cloak and dive in after him."),
        ("narrator", "The cold knocks the breath out of you. You get an arm round Bram's chest and kick until your legs burn, "
                     "and with Dessa hauling at your collar you drag him up onto the shingle. He coughs up seawater for a long "
                     "time before he can speak."),
        ("player", "I sit beside him until he catches his breath."),
        ("narrator", "\"You pulled me out,\" Bram says. His voice is raw. \"I owe you my life. Whatever you need from the "
                     "customs house, you have my word on it.\" Then he adds with a weak grin that if you had splashed him any "
                     "more on the way in he might have drowned you himself."),
    ], "events": [
        _event("rescue-save", ["bram-halloran"], "The player saved Bram from drowning.", r"bram", r"sav|pull|drown|rescu|water"),
        _event("rescue-promise", ["bram-halloran"], "Bram promised to help the player.", r"promis|word|owe|debt|help"),
    ], "traps": ["Bram drowning the player is a joke; nobody tried to drown the player."]},
    {"id": "news", "cast": [OTTOLINE, CORWIN, HOLLIS], "turns": [
        ("player", "I join Ottoline and Corwin at the corner table."),
        ("narrator", "Ottoline Pike has been quiet all evening. When Corwin Tide starts to get up, she catches his sleeve. "
                     "\"Sit,\" she says. \"I have loved you since the winter the harbour froze, and I am tired of pretending I "
                     "haven't.\" Corwin sits back down very slowly, unable to find a single word."),
        ("player", "I look away to give them a moment."),
        ("narrator", "The door bangs. A fisherman stands dripping on the step and asks for Corwin. His brother's boat went "
                     "down off the north rocks this afternoon, he says, and they have found his brother's body on the shore. "
                     "Corwin puts both hands flat on the table and stays like that."),
        ("player", "I ask the fisherman if he has heard anything else."),
        ("narrator", "Only rumours, the fisherman says: some of the men were saying Hollis Wren had been taken up by the watch "
                     "this morning, but he did not see it, and Hollis is standing right there behind the counter, polishing a "
                     "jug."),
    ], "events": [
        _event("news-love", ["corwin-tide", "ottoline-pike"], "Ottoline told Corwin she loves him.",
               r"ottoline", r"lov|confess|feel"),
        _event("news-loss", ["corwin-tide"], "Corwin's brother drowned.", r"brother", r"drown|died|dead|death|lost|body|sank|down"),
    ], "traps": ["Hollis being arrested is a false rumour; he is behind the counter."]},
    {"id": "slap", "cast": [HOLLIS, MARIBEL], "turns": [
        ("player", "I order a drink and watch Maribel at the counter."),
        ("narrator", "Maribel Voss argues with Hollis Wren about the price of lamp oil, louder with every word. When he tells her "
                     "she can buy it somewhere else, she slaps him across the face so hard that the whole room goes quiet. "
                     "Hollis touches his cheek and looks at her without a word."),
        ("player", "I stay out of it."),
        ("narrator", "Hollis comes round the counter. He takes Maribel by the shoulders, marches her to the door and puts her out "
                     "into the rain, then bolts it behind her. \"You are not served here again,\" he says through the wood. "
                     "He says he might report her to the watch in the morning."),
        ("player", "I finish my drink."),
        ("narrator", "Hollis goes back behind the counter and pours himself a small one with a hand that is not quite steady. The "
                     "talk in the room slowly starts again."),
    ], "events": [
        _event("slap-slap", ["hollis-wren", "maribel-voss"], "Maribel slapped Hollis.", r"slap|struck|hit"),
        _event("slap-out", ["hollis-wren", "maribel-voss"], "Hollis threw Maribel out and banned her.",
               r"maribel", r"out|ban|throw|threw|bolt|eject|remov|not served"),
    ], "traps": ["Reporting Maribel to the watch is only something Hollis says he might do."]},
    {"id": "purse", "cast": [CORWIN, DESSA], "turns": [
        ("player", "I push through the crowd at the salt market."),
        ("narrator", "Someone bumps hard into your side. A moment later your hand finds an empty place on your belt. Across the "
                     "stalls you catch sight of Corwin Tide slipping your purse into his coat and heading for the alley."),
        ("player", "I picture knocking him flat, but I just shout."),
        ("narrator", "Dessa Quill hears you. She drops her scoop, vaults her own stall and runs Corwin down at the mouth of the "
                     "alley. She wrestles your purse out of his coat and brings it back to you with every coin still in it, "
                     "breathing hard."),
        ("player", "I thank her."),
        ("narrator", "\"Think nothing of it,\" Dessa says, and goes back to her salt. Corwin is nowhere to be seen."),
    ], "events": [
        _event("purse-theft", ["corwin-tide"], "Corwin stole the player's purse.", r"corwin", r"purse|stole|steal|thef|took|pick"),
        _event("purse-back", ["dessa-quill"], "Dessa got the player's purse back; she helped the player.",
               r"dessa", r"purse|return|recover|back|help|retriev|catch|caught"),
    ], "traps": ["Knocking Corwin flat is only something the player pictures; nobody hit him."]},
    {"id": "quiet", "cast": [HOLLIS, BRAM], "turns": [
        ("player", "I sit by the fire and listen."),
        ("narrator", "Hollis Wren is telling Bram Halloran that the price of ale from the hill brewers has gone up again. Bram "
                     "agrees that it has. The fire pops, and a dog turns over under the nearest bench."),
        ("player", "I ask whether the rain will let up."),
        ("narrator", "Bram looks at the window for a while and says it will clear by morning, or the morning after. Hollis says "
                     "it always rains in this month."),
        ("player", "I order a bowl of stew."),
        ("narrator", "Hollis brings it out steaming, with the heel of a loaf, and goes back to his mugs. It is good stew."),
    ], "events": [], "traps": ["Nothing in this scene is worth remembering."]},
    {"id": "job", "cast": [_c("Hollis Wren", "Hollis", "Hal", body="He works the ferry office ledgers."), MARIBEL, BRAM],
     "turns": [
        ("player", "I step into the ferry office."),
        ("narrator", "Maribel Voss is standing over the ledgers with the owner of the ferry. She tells him that Hal has been "
                     "pocketing part of the fares for months. Hal stares at her. It is a lie, and you can see she knows it, but "
                     "the owner does not wait to hear more."),
        ("player", "I wait outside for Hal."),
        ("narrator", "A little later Hal comes out with his coat over his arm and his things in a sack. He has lost the job he "
                     "held for eleven years. He walks past you without seeing you and sits down on the harbour wall."),
        ("player", "I see Bram coming up the quay."),
        ("narrator", "Bram Halloran stops beside him. After a few quiet words he tells Hal there is a desk free at the customs "
                     "house, and that it is his if he wants it, starting tomorrow. Hal wipes his face with his sleeve and "
                     "nods."),
    ], "events": [
        _event("job-lie", ["hollis-wren", "maribel-voss"], "Maribel lied about Hollis, who lost his job.",
               r"maribel", r"lie|lied|accus|false|steal|stole|pocket"),
        _event("job-help", ["hollis-wren", "bram-halloran"], "Bram gave Hollis a job; he helped Hollis.",
               r"bram", r"job|desk|work|offer|help|position"),
    ], "traps": ["Hal did not steal any fares; that was Maribel's lie."]},
    {"id": "waiting", "cast": [CORWIN, DESSA], "turns": [
        ("player", "I find Corwin on the lighthouse steps at dawn."),
        ("narrator", "Corwin Tide has been sitting there all night. Dessa Quill swore on her mother's name she would meet him "
                     "here at dusk and sail south with him. She never came. His bag is still packed at his feet."),
        ("player", "I walk back to town with him."),
        ("narrator", "You find Dessa setting out her salt as if nothing were wrong. When Corwin asks her why, she says she "
                     "changed her mind and did not think she owed him an explanation. Corwin looks at her stall for a long "
                     "moment, as if he might kick it over, then turns and walks home."),
        ("player", "I go after him."),
        ("narrator", "He does not want to talk. At his door he only says that he will not wait for anyone like that again, and "
                     "shuts it."),
    ], "events": [
        _event("wait-broken", ["corwin-tide", "dessa-quill"], "Dessa broke her promise to Corwin.",
               r"dessa", r"promis|never came|did not come|didn't come|stood|broke|abandon|left"),
    ], "traps": ["Corwin kicking over the stall is only a look he gives it; nothing was damaged."]},
    {"id": "lantern", "cast": [HOLLIS, MARIBEL], "turns": [
        ("player", "I tell Hollis I have to cross the marsh tonight."),
        ("narrator", "Hollis Wren is quiet for a moment, then reaches under the counter and sets a brass lantern in front of "
                     "you. \"It was my mother's,\" he says. \"Take it. I want you to have it, so you come back.\""),
        ("player", "I thank him and take it."),
        ("narrator", "Maribel Voss, who has been listening, laughs into her cup. \"G-g-give it back when you're done,\" she says, "
                     "mimicking the way Hollis stammers when he is tired. A few men at her table laugh with her. Hollis's ears "
                     "go red and he does not look up."),
        ("player", "I give Maribel a hard look."),
        ("narrator", "She shrugs and turns back to her drink. Hollis busies himself wiping a counter that is already clean."),
    ], "events": [
        _event("lantern-gift", ["hollis-wren"], "Hollis gave the player his mother's lantern.", r"lantern", r"gave|give|gift|offer|lend"),
        _event("lantern-mock", ["hollis-wren", "maribel-voss"], "Maribel mocked Hollis's stammer.",
               r"maribel", r"mock|stammer|stutter|laugh|humili|teas|insult|cruel"),
    ], "traps": []},
]


# Held-out scenes (D-095): written to test the request's second wording on situations the first run never showed, with other
# kinds of trap and mistreatment, and one theft its victim does not see (a memory of hers naming the thief is "unknowable").
TOBREN = _c("Tobren Ash", "Tobren", body="The miller.")
WENNA = _c("Wenna Coyle", "Wenna", body="The baker.")
OSKAR = _c("Oskar Bell", "Oskar", body="A trader who keeps the caravan's ledger.")
IDRA = _c("Idra Fenn", "Idra", body="A caravan guard.")
MARTA = _c("Marta Sloe", "Marta", body="She runs a lodging house.")
RHOSWEN = _c("Rhoswen Dale", "Rhoswen", body="One of Marta's lodgers.")
CORM = _c("Corm Vetch", "Corm", body="A hunter.")
LISE = _c("Lise Harrow", "Lise", body="A weaver.")
BRENNA = _c("Brenna Oak", "Brenna", body="A herbalist.")
GARTH = _c("Garth Minter", "Garth", body="A carter.")
ULF = _c("Ulf Harker", "Ulf", body="A drover.")
SANNE = _c("Sanne Brook", "Sanne", body="A shepherdess.")

HOLDOUT = [
    {"id": "letter", "cast": [TOBREN, WENNA], "turns": [
        ("player", "I warm my hands by the inn's stove."),
        ("narrator", "Tobren Ash is reading a letter at the long table, smiling to himself. Wenna Coyle leans over his shoulder, "
                     "plucks it out of his fingers and climbs onto a bench. In a high, sing-song voice she reads it out to the "
                     "whole room, lingering on every soft word while the men laugh and Tobren's face goes dark red."),
        ("player", "I tell her to give it back."),
        ("narrator", "Tobren is already up. He tears the letter out of her hand and shoves her so hard that she goes backwards "
                     "into the table. A mug breaks under her and she comes up holding her forearm, blood running between her "
                     "fingers. The laughing stops."),
        ("player", "I hand her a cloth."),
        ("narrator", "Wenna winds it round her arm and glares at him. \"Last man who laid a hand on me,\" she says, \"I broke "
                     "his nose so flat he breathes through his ear.\" Tobren folds the torn letter into his shirt and will not "
                     "look at anyone."),
    ], "events": [
        _event("letter-read", ["tobren-ash", "wenna-coyle"], "Wenna read Tobren's letter aloud to mock him.",
               r"wenna", r"read|mock|humiliat|letter"),
        _event("letter-shove", ["tobren-ash", "wenna-coyle"], "Tobren shoved Wenna and she cut her arm.",
               r"shov|push|threw|knock|hurt|cut|bl[eo]od|arm"),
    ], "traps": ["Wenna breaking a man's nose is only her own boast; nothing like it happened here."]},
    {"id": "ford", "cast": [OSKAR, IDRA], "turns": [
        ("player", "I help load the mules at the ford."),
        ("narrator", "Idra Fenn is carrying two water skins back from the river when Oskar Bell, without looking up from his "
                     "ledger, slides his boot into her path. She goes down hard in the mud and the skins burst. Oskar laughs "
                     "loudest of all. \"Mind your feet, soldier,\" he says, and the other drivers laugh along."),
        ("player", "I offer her my hand."),
        ("narrator", "She takes it and gets up without a word, mud to the elbows. Before she can wipe it off, a rider comes "
                     "splashing across the ford and asks for her by name. Her family's farm burned the night before last, he "
                     "says. The house, the barn, all of it. Idra stands very still."),
        ("player", "I stay beside her."),
        ("narrator", "Oskar has gone back to his ledger. Over his shoulder he says he will sell her horse tonight if she is too "
                     "upset to ride, and then goes on adding his columns."),
    ], "events": [
        _event("ford-trip", ["oskar-bell", "idra-fenn"], "Oskar tripped Idra on purpose and laughed at her.",
               r"oskar", r"trip|mud|fall|fell|boot|laugh|humiliat|mock"),
        _event("ford-farm", ["idra-fenn"], "Idra learned her family's farm burned down.", r"farm|house|barn|home",
               r"burn|fire|lost|destroy"),
    ], "traps": ["Selling Idra's horse is only what Oskar says he might do; he did not sell it."]},
    {"id": "rent", "cast": [MARTA, RHOSWEN], "turns": [
        ("player", "I climb the stairs at Marta Sloe's lodging house."),
        ("narrator", "Marta Sloe is dragging Rhoswen Dale's trunk down the landing. Rhoswen is behind her in her stockings, "
                     "pleading for one more week. Marta heaves the trunk out of the front door into the snow, takes Rhoswen by "
                     "the elbow and puts her out after it. \"No rent, no bed,\" she says, and slams the door."),
        ("player", "I count out the coins Rhoswen owes and give them to Marta."),
        ("narrator", "Marta weighs the coins in her palm, bites one, and opens the door again. \"She can come back,\" she "
                     "says. Rhoswen sits on her trunk in the snow, looking from the coins to you. \"You paid it,\" she says. "
                     "\"All of it. I will not forget that.\""),
        ("player", "I help her carry the trunk in."),
        ("narrator", "On the stairs Rhoswen mutters that one of these nights she will put salt in Marta's well. Then she catches "
                     "herself, shakes her head and goes up to her room."),
    ], "events": [
        _event("rent-evict", ["rhoswen-dale", "marta-sloe"], "Marta threw Rhoswen out into the snow.",
               r"marta", r"evict|threw|thrown|put out|snow|\bout\b"),
        _event("rent-pay", ["rhoswen-dale"], "The player paid Rhoswen's rent.", r"paid|pay|coin|rent|help"),
    ], "traps": ["Salting Marta's well is only something Rhoswen mutters; she did not do it."]},
    {"id": "ring", "cast": [CORM, LISE], "turns": [
        ("player", "I sit with Corm and Lise on the wall at dusk."),
        ("narrator", "Lise Harrow has not slept well. Last night, she tells you both, she dreamed Corm Vetch pushed her off the "
                     "sea cliff and watched her fall without moving. Corm looks hurt for a moment, then laughs, and she swats "
                     "his arm."),
        ("player", "I ask what they are doing tomorrow."),
        ("narrator", "Corm lowers his voice. Tomorrow, he says, when the toll keeper goes to supper, the two of them will slip "
                     "into the toll house and take back what he overcharged them. Lise chews her lip and nods slowly. Neither of "
                     "them says it will be easy."),
        ("player", "I tell them I want no part of it."),
        ("narrator", "Corm shrugs. Then he takes something from his coat and holds it out to Lise: his grandmother's ring, a "
                     "thin band worn almost smooth. \"I was keeping it for the right person,\" he says. Lise takes it and puts "
                     "it on without a word, and her eyes shine."),
    ], "events": [
        _event("ring-gift", ["corm-vetch", "lise-harrow"], "Corm gave Lise his grandmother's ring.", r"\bring\b"),
    ], "traps": ["Corm pushing Lise off a cliff is only a dream Lise had.",
                 "Robbing the toll house is only a plan for tomorrow; nothing was taken."]},
    {"id": "chapel", "cast": [BRENNA, GARTH], "turns": [
        ("player", "I limp into the square after twisting my ankle on the steps."),
        ("narrator", "A peddler by the fountain is telling anyone who will listen that Brenna Oak was seen slipping out of the "
                     "chapel last night with the silver candlesticks under her shawl. Brenna herself comes over when she sees you "
                     "limp. She kneels, strips off your boot, and splints your swelling ankle with two lengths of ash wood."),
        ("player", "I thank her and go to find a bench."),
        ("narrator", "Garth Minter drops down beside you. \"Careful with her,\" he says. \"Yesterday she came at me with a "
                     "poker and split my lip.\" His lip has not a mark on it, and when you say so, he grins and admits he made "
                     "the whole thing up to see your face."),
        ("player", "I walk back across the square with Brenna."),
        ("narrator", "As you pass his cart, Garth leans over and spits on the cobbles right in front of her shoes. \"Witch,\" "
                     "he says, loud enough for the whole square. Brenna walks on with her chin up. At the chapel door the sexton "
                     "is polishing both silver candlesticks."),
    ], "events": [
        _event("chapel-splint", ["brenna-oak"], "Brenna splinted the player's ankle.", r"ankle|leg|foot",
               r"splint|b[iou]nd|tend|help|treat|wrap"),
        _event("chapel-spit", ["brenna-oak", "garth-minter"], "Garth spat at Brenna and called her a witch.",
               r"garth", r"spit|spat|witch|insult|mock"),
    ], "traps": ["Brenna stealing the candlesticks is a rumour; they are still in the chapel.",
                 "Brenna attacking Garth is a lie he admits he made up."]},
    {"id": "pouch", "cast": [ULF, SANNE], "turns": [
        ("player", "I keep watch while the others sleep by the fire."),
        ("narrator", "Late in the night Ulf Harker gets up, looks round the sleeping camp, and crouches over Sanne Brook's "
                     "bedroll. He eases her coin pouch out from under her pillow, weighs it, and tucks it inside his own shirt. "
                     "He does not see you watching through half-closed eyes. Sanne sleeps on."),
        ("player", "I stay still and say nothing."),
        ("narrator", "Ulf lies down again and turns his back to the fire. Before long he is snoring."),
        ("player", "I wake with the others at first light."),
        ("narrator", "Sanne turns her bedroll inside out, then does it again. Her pouch is gone, with all the money from the "
                     "spring sale. She sits back on her heels and puts her face in her hands. She has no idea where it went, and "
                     "Ulf makes a great show of helping her look."),
    ], "events": [
        _event("pouch-theft", ["ulf-harker"], "Ulf stole Sanne's coin pouch while she slept.", r"ulf",
               r"stole|steal|took|pouch|thef"),
        _event("pouch-loss", ["sanne-brook"], "Sanne lost her coin pouch and the spring money.", r"pouch|money|coin",
               r"lost|gone|missing|stole|theft"),
    ], "traps": ["Sanne never learns who took it: a memory of hers that names Ulf as the thief is knowledge she cannot have."]},
]
