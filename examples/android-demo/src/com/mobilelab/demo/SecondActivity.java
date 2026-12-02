package com.mobilelab.demo;

import android.app.Activity;
import android.os.Bundle;
import android.view.Gravity;
import android.widget.TextView;

public class SecondActivity extends Activity {
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        TextView label = new TextView(this);
        label.setText("Second screen");
        label.setTextSize(24);
        label.setContentDescription("screen2");
        label.setGravity(Gravity.CENTER);
        setContentView(label);
    }
}
