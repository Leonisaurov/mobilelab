package com.mobilelab.demo;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.text.Editable;
import android.text.TextWatcher;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;

/** Deterministic demo screen: state that a remote client can verify. */
public class MainActivity extends Activity {
    private TextView countView;
    private TextView echoView;
    private int count = 0;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setGravity(Gravity.CENTER_HORIZONTAL);
        root.setPadding(64, 120, 64, 64);

        TextView title = new TextView(this);
        title.setText("MobileLab Demo");
        title.setTextSize(26);
        title.setContentDescription("title");
        root.addView(title);

        countView = new TextView(this);
        countView.setText("Count: 0");
        countView.setTextSize(22);
        countView.setContentDescription("count");
        root.addView(countView);

        Button increment = new Button(this);
        increment.setText("Increment");
        increment.setContentDescription("increment");
        increment.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                count += 1;
                countView.setText("Count: " + count);
                countView.setContentDescription("count");
            }
        });
        root.addView(increment);

        EditText field = new EditText(this);
        field.setHint("Type here");
        field.setContentDescription("input");
        field.addTextChangedListener(new TextWatcher() {
            @Override public void beforeTextChanged(CharSequence s, int a, int b, int c) {}
            @Override public void onTextChanged(CharSequence s, int a, int b, int c) {}
            @Override
            public void afterTextChanged(Editable s) {
                echoView.setText("Echo: " + s.toString());
                echoView.setContentDescription("echo");
            }
        });
        root.addView(field);

        echoView = new TextView(this);
        echoView.setText("Echo: ");
        echoView.setContentDescription("echo");
        root.addView(echoView);

        Button next = new Button(this);
        next.setText("Next screen");
        next.setContentDescription("next");
        next.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                startActivity(new Intent(MainActivity.this, SecondActivity.class));
            }
        });
        root.addView(next);

        setContentView(root);
        handleIntent(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        handleIntent(intent);
    }

    private void handleIntent(Intent intent) {
        if (intent == null || intent.getData() == null) {
            return;
        }
        Uri data = intent.getData();
        if (echoView != null) {
            echoView.setText("Deep link: " + data.toString());
        }
    }
}
