# Hotel WhatsApp booking assistant (prototype)

## Try it offline
    python test_flow.py

## Connect a WhatsApp test number
1. In Meta for Developers, create a business app and add WhatsApp. Note the test number's phone number ID, a token, the app secret and the API version shown.
2. Add your own numbers as test recipients (one for staff, one for the guest).
3. Install and configure:

       pip install -r requirements.txt
       export WA_TOKEN=... APP_SECRET=... VERIFY_TOKEN=choose-a-string GRAPH_VERSION=vXX.X
       export TZ=Africa/Nairobi
       export ANTHROPIC_API_KEY=...   # optional; without it, questions get the hotel's fact sheet
       python seed.py <phone_number_id> <staff_number>
       uvicorn app:app --port 8000

4. Expose port 8000 over HTTPS (a tunnel is fine for testing). Set the webhook URL to https://<your-host>/webhook with your VERIFY_TOKEN, and subscribe to `messages`.

Staff send any message to get the menu. Guests send "book", "person" or a question.

## Before a real hotel uses it
- Staff alerts fail if that staff member has not messaged in the last 24 hours. Add an approved template.
- A failed send is only logged, with no retry.
- No payments yet. SQLite here; move to PostgreSQL for several hotels.
- Guest messages go to the AI service when a key is set. Tell the hotel, and agree how long data is kept.
