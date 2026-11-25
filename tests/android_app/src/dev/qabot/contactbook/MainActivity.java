package dev.qabot.contactbook;

import android.app.Activity;
import android.os.Bundle;
import android.text.InputType;
import android.view.Gravity;
import android.widget.Button;
import android.widget.EditText;
import android.widget.ImageButton;
import android.widget.LinearLayout;
import android.widget.TextView;

/**
 * A small Android app with known faults, for the tests of the Android QA engineer.
 *
 * It is the same contact book as tests/desktop_app.py: a Name field, an Email field and
 * three buttons. Three faults are put in on purpose:
 *
 *   1. "Save" takes the form with every field empty: it shows "Saved." and no error.
 *   2. "Help" makes the app crash.
 *   3. The star button has no label, so TalkBack cannot say what it does.
 *
 * Everything else works. QA Bot must find exactly these three faults.
 */
public class MainActivity extends Activity {
    private EditText name;
    private EditText email;
    private TextView status;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        float dp = getResources().getDisplayMetrics().density;
        int pad = (int) (20 * dp);

        LinearLayout page = new LinearLayout(this);
        page.setOrientation(LinearLayout.VERTICAL);
        page.setPadding(pad, pad * 3, pad, pad);

        TextView title = new TextView(this);
        title.setText("Contact book");
        title.setTextSize(26);
        page.addView(title);

        name = field("Name", InputType.TYPE_CLASS_TEXT);
        page.addView(name);
        email = field("Email", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_EMAIL_ADDRESS);
        page.addView(email);

        status = new TextView(this);
        status.setTextSize(18);
        status.setPadding(0, pad / 2, 0, pad / 2);
        page.addView(status);

        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.addView(button("Save", () -> status.setText("Saved.")));  // fault 1: the empty fields are not checked
        row.addView(button("Clear", () -> {
            name.setText("");
            email.setText("");
            status.setText("");
        }));
        row.addView(button("Help", () -> {
            throw new IllegalStateException("The help text is missing");  // fault 2: the app crashes
        }));
        ImageButton star = new ImageButton(this);  // fault 3: no content description
        star.setImageResource(android.R.drawable.btn_star);
        row.addView(star);
        page.addView(row);

        setContentView(page);
    }

    private EditText field(String hint, int type) {
        EditText edit = new EditText(this);
        edit.setHint(hint);
        edit.setInputType(type);
        edit.setTextSize(20);
        return edit;
    }

    private Button button(String text, Runnable action) {
        Button button = new Button(this);
        button.setText(text);
        button.setOnClickListener(view -> action.run());
        return button;
    }
}
