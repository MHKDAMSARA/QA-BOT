"""The AI QA engineer: test a web app the way a QA engineer does.

1. Explore (qa.studio.browse, qa.studio.explore): open the app in a real browser and
   write down every page, form, field and button.
2. Plan (qa.studio.plan): write test cases. Fixed rules give the cases that every app
   needs (empty required fields, wrong email, the longest input, the phone screen);
   the local model adds cases from the description of the app.
3. Run (qa.studio.run): do every step in the browser, check the result, take a picture
   of every step, and write a bug with its steps when a check fails twice.
4. Report (qa.studio.web, qa.studio.xlsx): the results, the bugs, an Excel file.

Everything is stored in one SQLite file (qa.studio.db). Steps that change data in the
app (sending a form) run only when the owner said that the app is theirs.
"""
