"""What the benchmark's people say: meeting scripts, dictation clips, the
Vocabulary and the people (a name and a macOS voice each).

Everything here is made up. The voices are the ones macOS ships with
(`say -v '?'`); nothing is downloaded. Each script line is
`(who, text)` or `(who, text, options)`:

  overlap  seconds this line starts before the previous main line ends
  bc       a short reply ("Yeah.", "Mm.") said DURING the previous main
           line, at `at` (0..1) of the way through it; it does not move the
           conversation on
  cut      this line is cut short: the next line starts 0.35 s before it ends
  pause    seconds of silence before this line (a longer gap than usual)

The words are written as people say them (numbers in words), so the
reference transcript is exactly what was spoken. UK spellings throughout.
"""
from __future__ import annotations

# The owner of the computer: the microphone ("Me"). The same voice in every
# meeting and dictation, as it would be.
ME = "me"

# id: (name, macOS voice). Every voice in one meeting has a different base
# voice (no "Eddy (UK)" beside "Eddy (US)"); some people come back in later
# meetings with the same voice, as colleagues do.
PEOPLE = {
    "me": ("Me", "Daniel"),
    "nour": ("Nour", "Flo (English (UK))"),
    "kofi": ("Kofi", "Reed (English (UK))"),
    "siobhan": ("Siobhan", "Moira"),
    "priya": ("Priya", "Kathy"),       # not "Tara": that neural voice gives a different rendering now and then
    "callum": ("Callum", "Rocko (English (UK))"),
    "ngozi": ("Ngozi", "Tessa"),
    "aoife": ("Aoife", "Shelley (English (UK))"),
    "rhys": ("Rhys", "Eddy (English (UK))"),
    "marta": ("Marta", "Karen"),
    "dev": ("Dev", "Rishi"),
    "zainab": ("Zainab", "Samantha"),
    "tomasz": ("Tomasz", "Ralph"),
    "eilidh": ("Eilidh", "Sandy (English (UK))"),
    "hamish": ("Hamish", "Grandpa (English (UK))"),
    "ffion": ("Ffion", "Grandma (English (UK))"),
}

# The owner's Vocabulary (the Vocabulary page): colleagues and product words.
VOCAB = ["Nour", "Siobhan", "Kofi", "Ngozi", "Aoife", "Rhys", "Eilidh", "Ffion", "Zainab", "Tomasz",
         "Callum", "Priya", "Halcyon", "Brightwater", "Supabase", "PostHog", "Grafana", "Xero", "Figma",
         "Kubernetes", "Monzo", "Shoreditch"]
# "Sounds like" spellings an owner with these names would plausibly have added.
SOUNDS_LIKE = {"Siobhan": ["Shivon", "Shivaun"], "Aoife": ["Eefa"], "Eilidh": ["Ailey", "Ayley"],
               "Nour": ["Noor"]}
# Names that are NOT in the Vocabulary (to see what the list is worth).
OTHER_NAMES = ["Tadhg", "Saoirse", "Hamish", "Marta", "Dev", "Zoe", "Sam", "Alex"]
# Everyday words that sound like a Vocabulary entry: they must stay as they are.
LOOKALIKES = {"our": "Nour", "coffee": "Kofi", "zero": "Xero"}
# UK spellings the scripts use, to see whether they come back the UK way.
UK_WORDS = ["organise", "organised", "colour", "colours", "programme", "centre", "realise", "prioritise",
            "favour", "apologise", "cancelled", "cancellation", "finalise", "neighbours", "behaviour",
            "travelled", "licence", "analyse"]

# ── meetings ────────────────────────────────────────────────────────────────

M2 = [  # a weekly one-to-one
    ("me", "Morning Nour. How was the trip back from Manchester?"),
    ("nour", "Morning. Long, honestly. The train was cancelled at Crewe, so I didn't get home until about half past eleven."),
    ("me", "Oh no.", {"bc": True, "at": 0.7}),
    ("me", "That's rubbish. Well, thanks for making time this morning. I wanted to go through the Halcyon launch and the Brightwater renewal."),
    ("nour", "Sure. Shall I start with Brightwater, since that one has a deadline?"),
    ("me", "Yes, go for it."),
    ("nour", "So their contract ends on the thirty first of January. They've asked for a quote for another two years, and they want to add the reporting module."),
    ("me", "Right.", {"bc": True, "at": 0.55}),
    ("nour", "Last year they paid eighteen thousand pounds. With the reporting module on top, the list price would be twenty four thousand five hundred."),
    ("me", "And what are they hoping to pay?"),
    ("nour", "Their finance director said anything over twenty thousand needs board approval, which would push the decision into March."),
    ("me", "So if we come in just under twenty thousand, they can sign it themselves this month."),
    ("nour", "Exactly. I was thinking nineteen thousand eight hundred, with the reporting module free for the first six months, then a price review."),
    ("me", "I like that. It keeps them, and we're not giving the module away for ever. Can you check the margin with Kofi before you send it?"),
    ("nour", "Already did. He says we're still at about thirty two percent, which is above our floor of twenty five."),
    ("me", "Perfect. Then send it today if you can."),
    ("nour", "Will do. I'll copy you in."),
    ("me", "Great. Now, the Halcyon launch. Where are we on the new onboarding screens?"),
    ("nour", "The designs are finished in Figma. Siobhan signed them off on Friday, apart from the colour of the sign up button, which she wants to test."),
    ("me", "Test how? We don't have that much traffic yet.", {"overlap": 0.3}),
    ("nour", "A simple split. Half the visitors see the green one, half see the grey one. PostHog can tell us within a week if one is clearly better."),
    ("me", "Okay, fair enough. And the back end?"),
    ("nour", "That's the bit I'm worried about. The move to Supabase is about two thirds done, but the login flow still points at the old", {"cut": True}),
    ("me", "Sorry, the old database?"),
    ("nour", "Yes, the old database. If we launch before that's moved, every new account has to be copied across by hand."),
    ("me", "That's not great. How long does the rest of the move need?"),
    ("nour", "Callum reckons four more days, so realistically the end of next week. Say Friday the twelfth."),
    ("me", "And the launch is planned for the fifteenth."),
    ("nour", "Which leaves one working day for testing. I'd rather move the launch to Tuesday the nineteenth."),
    ("me", "Mm.", {"bc": True, "at": 0.8}),
    ("me", "Let's do that. I'd much rather launch late than launch broken. I'll tell the marketing team this afternoon."),
    ("nour", "Thanks. One more thing. Our analytics budget is nearly gone. We've spent eleven hundred of the fifteen hundred pounds for the quarter."),
    ("me", "What's eating it?"),
    ("nour", "Mostly session recordings. I can turn those off for people who are logged in, which should halve the cost."),
    ("me", "Do it. We barely watch them anyway."),
    ("nour", "Okay. That's everything from me."),
    ("me", "Brilliant. So, actions. You send the Brightwater quote today, the launch moves to the nineteenth, and you turn off the recordings."),
    ("nour", "Yep, got it. Speak next week."),
    ("me", "Cheers, Nour. Bye."),
]

M3 = [  # a supplier call
    ("me", "Hi Siobhan, hi Kofi. Can you both hear me okay?"),
    ("siobhan", "Loud and clear, thanks."),
    ("kofi", "Yep, all good here."),
    ("me", "Great. So the main thing today is the spring order. Kofi, do you want to remind us where we landed last time?"),
    ("kofi", "Sure. We agreed in principle on twelve thousand boxes in three deliveries, at forty two pence a box, but we never confirmed the dates."),
    ("siobhan", "That's right. And since then our card supplier has put their prices up by about six percent, so I need to talk to you about that as well."),
    ("me", "Ah.", {"bc": True, "at": 0.75}),
    ("kofi", "Six percent on the whole order, or only on the later deliveries?", {"overlap": 0.25}),
    ("siobhan", "Only on anything that ships after the first of April. If the first delivery leaves us in March, it stays at forty two pence."),
    ("me", "So the sensible thing is to pull as much as we can into March."),
    ("siobhan", "That would be my advice, yes. We could do six thousand boxes by the twenty fourth of March, if you confirm by Friday."),
    ("kofi", "Six thousand is more than our warehouse in Leeds can take at once. We've only got space for about four and a half thousand right now."),
    ("me", "What if we split it? Four and a half thousand to Leeds, and the rest straight to the Bristol shop?"),
    ("kofi", "Bristol could take fifteen hundred, I think. Let me check with the manager there, but it should be fine."),
    ("siobhan", "That works for us. Two drop offs on the same van, and no extra charge if they're on the same day."),
    ("me", "Lovely.", {"bc": True, "at": 0.8}),
    ("me", "Brilliant. And the remaining six thousand would be after April, at the new price?"),
    ("siobhan", "Yes. Forty four and a half pence, so roughly an extra hundred and fifty pounds across the two later deliveries."),
    ("kofi", "That's manageable. I'd budgeted for worse, to be honest."),
    ("me", "Me too. Siobhan, can you send a revised quote with those numbers, so I can get it signed off?"),
    ("siobhan", "Of course. I'll have it with you by tomorrow lunchtime. Who should it be addressed to?"),
    ("me", "Address it to me, and copy Kofi and our finance inbox."),
    ("siobhan", "Will do. Now, the other thing I wanted to raise is the invoice from January. It's still showing as unpaid on our side."),
    ("kofi", "Which one is that?"),
    ("siobhan", "Invoice number eight three one five, for three thousand two hundred and sixty pounds. It was due on the fifteenth of February."),
    ("kofi", "Hang on, let me look. Right, I can see it in Xero. It's marked as approved, but it hasn't gone out in a payment run yet."),
    ("me", "That's on us, sorry. Why did it miss the run?"),
    ("kofi", "It looks like the purchase order number was missing, so it got stuck waiting for a match. I'll fix it today, and it'll go out on Thursday."),
    ("siobhan", "Thanks, that's really helpful. Our credit team was starting to ask questions."),
    ("me", "Understandable. Please apologise to them from us."),
    ("siobhan", "No problem at all. It happens."),
    ("kofi", "While we're on it, could we move to monthly invoices instead of one per delivery? It would make the matching much simpler."),
    ("siobhan", "I don't see why not. I'll need to check with our accounts team, but I'm fairly sure they can do that from April."),
    ("me", "Great. Anything else from either of you?"),
    ("kofi", "Just one question about the new printed lids. Are the samples still coming next week?"),
    ("siobhan", "They are. The printers said Wednesday, but I'd say Thursday to be safe. I'll send them over the moment they arrive."),
    ("kofi", "Perfect. I'll grab a coffee with the design team when they land, so we can look at the colours together."),
    ("me", "Sounds good. So, to recap. Siobhan sends the revised quote by tomorrow lunchtime, and Kofi pays invoice eight three one five on Thursday and checks Bristol."),
    ("siobhan", "That's everything. Thanks both."),
    ("kofi", "Thanks, Siobhan. Speak soon."),
    ("me", "Thanks, bye for now."),
]

M4 = [  # a team's weekly planning
    ("me", "Okay, let's get going. We've got thirty minutes and a lot to get through. Priya, can you start with the crash numbers?"),
    ("priya", "Sure. Since version three point two went out on Monday, the crash rate on Android has gone from zero point four percent to just over two percent."),
    ("callum", "Ouch.", {"bc": True, "at": 0.85}),
    ("me", "That's a big jump. Do we know what's causing it?"),
    ("priya", "Most of the crashes are on older Samsung phones, when people open the camera to scan a receipt. It looks like a memory problem."),
    ("ngozi", "I think I know what that is. We started loading the full size image before cropping it. On a phone with two gigabytes of memory, that's enough to kill the app."),
    ("callum", "So we just crop first and then load?", {"overlap": 0.3}),
    ("ngozi", "Basically, yes. It's a small change. I can have a fix ready by tomorrow afternoon."),
    ("me", "Great. Can we get that out as three point two point one, rather than waiting for the next full release?"),
    ("priya", "Yes, as long as it goes through the normal review. Google usually approves within a day or two."),
    ("me", "Okay. Ngozi owns the fix, and Priya handles the release. Next item. Callum, the server costs."),
    ("callum", "Right. So last month our cloud bill was four thousand one hundred pounds, which is about thirty percent more than we budgeted."),
    ("me", "Mm.", {"bc": True, "at": 0.6}),
    ("callum", "Most of the increase is the Kubernetes cluster. We scaled it up for the Black Friday traffic and never scaled it back down."),
    ("priya", "Classic.", {"bc": True, "at": 0.7}),
    ("me", "How much would we save by scaling it back?"),
    ("callum", "Probably around nine hundred pounds a month. I'd also like to move the image processing to a queue, which would save another three or four hundred."),
    ("ngozi", "If you're touching the image processing, can we talk first? My fix for the camera crash changes the same code."),
    ("callum", "Yeah, of course. Let's grab half an hour after this."),
    ("me", "Good. And Callum, can you set up an alert in Grafana, so we know if the bill starts creeping up again?"),
    ("callum", "Already on my list. I'll set it at three and a half thousand for the month."),
    ("me", "Perfect. Next, the Supabase move. Where are we?"),
    ("callum", "We're about eighty percent of the way there. The user tables are moved, and the payments tables are next. I'm aiming to finish by Friday the twelfth."),
    ("priya", "Is there any risk to the release? I don't want to ship three point three in the middle of a move."),
    ("callum", "No. Three point three isn't planned until the twenty sixth, so there's a clear two weeks in between."),
    ("ngozi", "Can I add one thing about three point three?"),
    ("me", "Go on."),
    ("ngozi", "The new search still has a bug where names with accents don't match. If you search for Zoe without the accent, you won't find", {"cut": True}),
    ("priya", "Sorry, is that on the iPhone as well, or only Android?"),
    ("ngozi", "Both. It's in the shared code. I've written a fix, but it needs another pair of eyes before I merge it."),
    ("priya", "I can review it this afternoon."),
    ("me", "Thanks, Priya. Is there anything blocking anyone right now?"),
    ("callum", "Only the test devices. We've got two working Android phones for four testers, so people are queueing."),
    ("me", "How much would two more cost?"),
    ("callum", "About three hundred and fifty pounds for two mid range ones."),
    ("me", "Order them today and put it on the team card. That's a much cheaper problem than another crash."),
    ("callum", "Will do. Thanks."),
    ("priya", "One last thing from me. The customer satisfaction score for last month came in at four point six out of five, up from four point three."),
    ("ngozi", "Oh, nice.", {"bc": True, "at": 0.9}),
    ("me", "That's great news. Let's share that at the all hands on Thursday."),
    ("priya", "I'll put a slide together. Should I include the crash numbers too, to be honest about it?"),
    ("me", "Yes, include both. People should see the good and the bad. Okay, let's recap the actions."),
    ("me", "Ngozi fixes the camera crash by tomorrow afternoon. Priya ships three point two point one and reviews the search fix."),
    ("me", "Callum scales the cluster back, sets the Grafana alert at three and a half thousand, and orders two test phones."),
    ("callum", "Got it."),
    ("ngozi", "Sounds good."),
    ("priya", "Yep. Thanks, everyone."),
    ("me", "Thanks all. Same time next week."),
]

M6 = [  # launch planning, six people
    ("me", "Right, I think everyone's here. Thanks for joining. This is the launch planning session for Halcyon, so let's try to leave with a plan and owners."),
    ("aoife", "Sounds good. Do you want me to share the timeline first?"),
    ("me", "Yes please, Aoife."),
    ("aoife", "So the launch date is now Tuesday the nineteenth of March, after the delay Nour mentioned. The press release goes out at seven in the morning, and the website switches over at eight."),
    ("nour", "And just to confirm, the delay is because of the database move, not the app itself."),
    ("rhys", "Good to know. That changes what we say to the press if anyone asks."),
    ("marta", "Do we have a budget yet? Last time we had no idea until two weeks before.", {"overlap": 0.3}),
    ("me", "We do. The total is twenty five thousand pounds, split between paid ads, the launch event and the video."),
    ("dev", "How much of that is for the video?"),
    ("me", "Six thousand for the video, twelve thousand for ads, and the rest for the event."),
    ("marta", "Twelve thousand for ads is fine for the first month, but I'd want to hold back about a third until we see which channels work."),
    ("rhys", "Agreed. Last year we spent everything in the first week and had nothing left when things finally took off."),
    ("nour", "Yeah.", {"bc": True, "at": 0.75}),
    ("aoife", "Can we talk about the event? I've been looking at venues in central London, and most of them are booked until April."),
    ("dev", "What about the space near Kings Cross we used for the summer party?"),
    ("aoife", "I asked. They have the twenty first of March free, but only in the evening, and it's four thousand two hundred for the night."),
    ("me", "That's a bit more than we planned. What's included?"),
    ("aoife", "Food and drinks for up to a hundred and twenty people, the sound system, and two members of staff."),
    ("marta", "Honestly, that's not bad for central London. The last place charged us more than that without food."),
    ("me", "Okay. Let's book it for now. Aoife, can you organise that and get the cancellation terms in writing?"),
    ("aoife", "Will do. I'll ask for a full refund up to two weeks before."),
    ("rhys", "Who are we inviting? Customers, press, or both?"),
    ("nour", "Both, I think. Maybe sixty customers, thirty press and partners, and the rest of the space for our own team."),
    ("dev", "I can pull together the customer list. I'd prioritise people who've given us feedback in the last six months."),
    ("me", "Good idea, Dev. That also makes it feel like a thank you rather than a sales pitch."),
    ("marta", "On the ads, are we still allowed to use the customer quotes from the case studies?"),
    ("rhys", "Only three of them. The other two asked us to check with their legal team first, and we're still waiting."),
    ("marta", "Then I'll build the first round around those three, and add the others later if they come through."),
    ("me", "Makes sense. What about the video? Dev, you were talking to the production company."),
    ("dev", "Yes. They can film on the fourth and fifth of March, and deliver a first cut by the eleventh. The final version would be ready by the fifteenth."),
    ("aoife", "That's tight, but it works. As long as we get the feedback to them quickly."),
    ("me", "Let's keep the feedback group small. Me, Nour and Rhys, and we turn it around within a day."),
    ("rhys", "Happy with that. I'll block out the morning of the twelfth."),
    ("nour", "Can I raise something about the website? The new pricing page still shows the old colours, and the sign up button is in the wrong place on mobile."),
    ("dev", "Is that the design from Figma, or the old one?", {"overlap": 0.3}),
    ("nour", "The old one. The new design is signed off, it just hasn't been built yet."),
    ("me", "How long would it take to build?"),
    ("nour", "Two or three days for one developer. I'll ask Callum if he can fit it in after the database move."),
    ("marta", "Please do. If we send twelve thousand pounds of ads to a page that looks broken on a phone, we're wasting money."),
    ("me", "Exactly. Nour, let's make that a launch blocker."),
    ("aoife", "I'll add it to the programme as a must have."),
    ("rhys", "One more thing on the press side. I'd like to offer an exclusive to one of the trade magazines, a week before launch."),
    ("me", "Which one are you thinking?"),
    ("rhys", "Retail Weekly. They've covered us twice before, and their editor was very positive last time."),
    ("marta", "As long as the exclusive doesn't stop us from running ads on launch day.", {"overlap": 0.25}),
    ("rhys", "It won't. The embargo would lift at seven on the nineteenth, the same time as everything else."),
    ("me", "Okay, go for it. Let's recap the owners before we run out of time."),
    ("me", "Aoife books the venue for the twenty first and gets the cancellation terms. Dev pulls the customer list and manages the video."),
    ("me", "Marta builds the first round of ads with the three approved quotes. Rhys handles the press exclusive with Retail Weekly."),
    ("me", "Nour gets the new pricing page built before launch. And I'll send the budget split to finance today."),
    ("dev", "Got it."),
    ("marta", "Sounds good."),
    ("aoife", "Thanks, everyone. I'll send the timeline round after this."),
    ("me", "Thanks all. Great session."),
]

M8 = [  # a quarterly review, eight people
    ("me", "Good afternoon, everyone. Thanks for joining the quarterly review. We've got a full agenda, so I'll keep my intro short."),
    ("me", "Zainab will take us through the numbers, then hiring with Eilidh, the office move with Hamish, and any other business at the end."),
    ("zainab", "Thanks. So, headline first. Revenue for the quarter was one point two million pounds, which is eight percent above plan and fourteen percent up on last year."),
    ("hamish", "Excellent.", {"bc": True, "at": 0.92}),
    ("zainab", "Recurring revenue is now ninety four thousand pounds a month. The main drag is churn, which went up from two point one to two point eight percent."),
    ("tomasz", "Do we know where the churn is coming from? Is it small customers or the bigger accounts?"),
    ("zainab", "Mostly small customers on the monthly plan. About sixty percent of the cancellations were people who'd been with us less than three months."),
    ("priya", "That matches what we see in the app. A lot of people sign up, connect one bank account, and never come back."),
    ("kofi", "Could we do more in the first week? A welcome call, maybe, or a short guided setup?", {"overlap": 0.3}),
    ("ffion", "We tried welcome calls in the spring. They worked, but they took about two hours a day of someone's time."),
    ("tomasz", "Two hours a day is a lot cheaper than losing those customers, though."),
    ("ffion", "True. I'm not against it, I just want us to realise what it costs before we promise it."),
    ("me", "Let's not decide that today. Ffion, could you and Priya put together a proposal, with the cost and the likely effect on churn?"),
    ("ffion", "Happy to. We can have something by the end of the month."),
    ("priya", "Yes, the twenty eighth should be fine."),
    ("me", "Thanks. Zainab, anything else on the numbers?"),
    ("zainab", "Just costs. We spent nine hundred and forty thousand pounds in the quarter, slightly under budget, mainly because two hires started later than planned."),
    ("eilidh", "Which is a nice lead into hiring.", {"overlap": 0.2}),
    ("me", "Go ahead, Eilidh."),
    ("eilidh", "So we've filled four of the six roles we planned for this quarter. The two still open are a senior engineer and a customer success manager."),
    ("kofi", "How long have those been open now?"),
    ("eilidh", "The engineering role about ten weeks, the customer success role about four. We've had plenty of applicants for the second, but not many for the first."),
    ("tomasz", "Are we paying enough for the engineering role? Seventy thousand is low for London these days."),
    ("eilidh", "That's the feedback we're getting. Most of the strong candidates are asking for eighty to eighty five."),
    ("zainab", "We could stretch to eighty, I think. Anything above that needs a conversation about the budget for next year."),
    ("me", "Let's go to eighty. And Eilidh, can you also look at whether a fully remote role widens the pool?"),
    ("eilidh", "Yes. I'd expect it to. I'll repost it on Monday with both changes."),
    ("hamish", "Can I come in on remote work? It affects the office move.", {"overlap": 0.3}),
    ("me", "Of course, Hamish. That's next anyway."),
    ("hamish", "So the lease on the current office ends on the thirtieth of June. We've found two options. A smaller space in Shoreditch, or staying where we are on a shorter lease."),
    ("kofi", "What's the difference in cost?"),
    ("hamish", "Shoreditch is about forty eight thousand a year. The current place would be sixty two thousand on a two year lease."),
    ("tomasz", "That's fourteen thousand a year. Is Shoreditch big enough?"),
    ("hamish", "For thirty desks, yes. We've got thirty eight people, but on an average day only about twenty two are in."),
    ("ffion", "Twenty two on an average day, but on Thursdays everyone comes in for the all hands."),
    ("hamish", "Fair point. We'd need to book a meeting room nearby for Thursdays, or move the all hands online."),
    ("priya", "Please don't move it online. It's the only day I see half the team.", {"overlap": 0.35}),
    ("zainab", "Ha, agreed.", {"bc": True, "at": 0.8}),
    ("me", "Let's keep Thursdays in person. Hamish, can you price a meeting room nearby for those days, and compare the total?"),
    ("hamish", "Will do. There's a business centre two streets away that rents rooms by the day. I'll get a quote this week."),
    ("eilidh", "If we move, can we make sure the new place has proper step free access? We've had two candidates ask about it."),
    ("hamish", "Yes, Shoreditch has a lift and step free entry. The current building doesn't, which is another point in its favour."),
    ("me", "Good. Then let's make a decision at the next review, with the full numbers. Any other business?"),
    ("kofi", "Just a quick one from operations. The new packaging supplier is working well, and we've cut our delivery costs by about eleven percent."),
    ("tomasz", "Nice work.", {"bc": True, "at": 0.88}),
    ("kofi", "Thanks. Siobhan at the supplier has been great. I'd like to sign a twelve month contract with them, if nobody objects."),
    ("zainab", "No objection from finance, as long as there's a three month break clause."),
    ("kofi", "I'll make sure it's in there."),
    ("tomasz", "One from me as well. The board meeting has moved from the eighth to the fifteenth of April, so the deadline for the slides moves too."),
    ("me", "Thanks, Tomasz. So the slides are due on the tenth instead of the third?"),
    ("tomasz", "Yes, the tenth. Same format as last time, please. Ten slides at most."),
    ("priya", "Ten slides at most. I'll believe it when I see it.", {"overlap": 0.25}),
    ("tomasz", "I know, I know."),
    ("me", "Okay. Let's wrap up. Ffion and Priya bring a proposal on the first week by the twenty eighth."),
    ("me", "Eilidh reposts the engineering role at eighty thousand and looks at remote. Hamish prices a meeting room for Thursdays."),
    ("me", "Kofi signs the supplier contract with a three month break clause, and everyone sends their slides to Tomasz by the tenth of April."),
    ("hamish", "Got it."),
    ("eilidh", "Thanks, all."),
    ("zainab", "Thanks, everyone."),
    ("me", "Thanks all. Have a good rest of the week."),
]

MEETINGS = {
    "m2": {"title": "One-to-one (2 people)", "script": M2},
    "m3": {"title": "Supplier call (3 people)", "script": M3},
    "m4": {"title": "Team planning (4 people)", "script": M4},
    "m6": {"title": "Launch planning (6 people)", "script": M6},
    "m8": {"title": "Quarterly review (8 people)", "script": M8},
}

# The 20-second version the test runs: three people, a few lines.
QUICK = [
    ("me", "Morning both. Shall we start with the Brightwater quote?"),
    ("nour", "Yes. It's nineteen thousand eight hundred pounds for two years."),
    ("kofi", "And the margin is about thirty two percent, which is fine.", {"overlap": 0.2}),
    ("me", "Great. Send it today, please."),
    ("nour", "Will do."),
]

# ── dictation ──────────────────────────────────────────────────────────────
# (id, person, text or [sentences], pause seconds between sentences)

RAMBLE_1 = [
    "Okay, so a few things for next week.",
    "First, I want to get the Brightwater renewal signed, ideally by Wednesday.",
    "Nour has the quote, and it's nineteen thousand eight hundred pounds for two years.",
    "Second, the Halcyon launch has moved to the nineteenth of March, so the marketing plan needs updating.",
    "I'll ask Aoife to send the new timeline round.",
    "Third, we need to sort out the office move.",
    "Hamish found a place in Shoreditch for about forty eight thousand a year, which is cheaper than where we are now.",
    "And finally, I need to book my train to Edinburgh for the conference on the twenty sixth.",
    "That's it for now.",
]

RAMBLE_2 = [
    "Right, let me think about the budget for next quarter.",
    "So the total we have is about two hundred and forty thousand pounds.",
    "Salaries are the biggest chunk, roughly a hundred and sixty thousand.",
    "Then there's the cloud bill, which Callum thinks we can bring down to around three thousand a month if we scale the cluster back.",
    "Marketing wants twenty five thousand for the launch, which feels like a lot, but the event and the video are both in there.",
    "What else.",
    "Office costs. The rent is about four thousand a month now, but that could change if we move to Shoreditch in July.",
    "Software. We pay for Figma, PostHog, Xero, and a few others.",
    "I think that's around eleven hundred pounds a month altogether, and honestly, we could probably cancel two or three of them.",
    "Hiring is the big question.",
    "If we hire the senior engineer at eighty thousand, plus the customer success manager, that's another hundred and twenty thousand a year, so roughly thirty thousand a quarter.",
    "Okay. So if I add all of that up, we're slightly over, maybe by five or six percent.",
    "I'll ask Zainab to check my numbers before Friday, and we can talk it through at the leadership meeting on Monday the third.",
    "One more thing. Remind me to send Tomasz the board slides by the tenth of April.",
]

DICTATION = [
    ("d01_short", "me", "Running ten minutes late, start without me.", 0.0),
    ("d02_nour_our", "me", "Hi Nour, can you send our slides to Kofi before Thursday? Thanks.", 0.0),
    ("d03_email", "me", "Hi Siobhan, thanks for the revised quote. We're happy with forty two pence a box for the March "
                        "delivery, and we'll confirm the April dates by Friday the eighth. Could you also send a copy of "
                        "invoice eight three one five? Best wishes.", 0.0),
    ("d04_list", "me", "Things to pick up on the way home. Eggs, oat milk, two lemons, a bag of granola, coffee beans, and "
                       "something for dinner on Saturday.", 0.0),
    ("d05_tech", "me", "Note for Callum. Push the Supabase change tonight, then check the PostHog dashboard and the Grafana "
                       "alerts first thing tomorrow. If the error rate is above zero point five percent, roll it back.", 0.0),
    ("d06_xero_zero", "me", "Reconcile the Xero account before the board meeting. The suspense balance should be zero by "
                            "the end of March, and the VAT return is due on the seventh of May.", 0.0),
    ("d07_names", "me", "Ask Tadhg and Saoirse whether Eilidh can cover the Friday shift, and remind Ngozi and Aoife that "
                        "the Brightwater demo has moved to half past two.", 0.0),
    ("d08_uk", "me", "We need to organise the programme for the open day, finalise the colour scheme for the visitor "
                     "centre, and apologise to the neighbours about the noise.", 0.0),
    ("d09_question", "me", "Quick question. Did anyone manage to book the room for Tuesday? And if not, should we just "
                           "use the kitchen?", 0.0),
    ("d10_thanks", "me", "Thank you very much.", 0.0),
    ("d11_ramble_1min", "me", RAMBLE_1, 0.7),
    ("d12_ramble_2min", "me", RAMBLE_2, 1.8),
    ("d13_other_voice", "siobhan", "Hiya Rhys, just checking you got my message about the Halcyon contract. Ffion needs it "
                                   "signed by Wednesday, otherwise we lose the discount.", 0.0),
    ("d14_other_voice", "dev", "Dev here. The Kubernetes upgrade is done, all forty servers are healthy, and I've moved the "
                               "Monzo payments to the new server.", 0.0),
    ("d15_silence", None, "", 0.0),
]

QUICK_DICTATION = [("q_d02", "me", "Hi Nour, can you send our slides to Kofi before Thursday?", 0.0)]
