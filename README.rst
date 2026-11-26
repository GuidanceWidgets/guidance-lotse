Lotse for Guidance Widgets
==========================

This fork of Lotse runs YAML guidance strategies for Guidance Widgets. A widget sends application data and interaction history. Lotse returns suggestions and processes accept, reject, and snooze responses.

Run the demo
------------

Follow the `demo setup <https://github.com/LEONL0VE/guidance-demo#setup>`_. Clone this repository as ``guidance-lotse`` beside ``guidance-demo`` and ``guidance-widgets``. After setup, run ``npm run dev`` from the demo folder to start Lotse and the web app together.

Write a strategy
----------------

The `Single Slider strategy <https://github.com/LEONL0VE/guidance-demo/blob/main/config/lotse/strategy_configs/single_slider.yaml>`_ identifies the widget and selects an action. The `action <https://github.com/LEONL0VE/guidance-demo/blob/main/config/lotse/strategy_configs/actions/previous_value.yaml>`_ decides when to suggest earlier values and how to handle feedback.

For standalone setup, configuration, and the HTTP endpoints, see the `Guidance Widgets integration guide <lotse/integrations/guidance_widgets/README.md>`_. The `Lotse framework guide <documentation/lotse.rst>`_ covers native strategies, actions, and WebSockets.

Development
-----------

With the demo configuration in the sibling ``guidance-demo`` folder, run the adapter tests from this repository in the configured Python environment.

.. code-block:: sh

   python -m unittest discover -s tests

Based on `Lotse <https://github.com/lotse-guidance/lotse>`_ by Fabian Sperrle, Davide Ceneda, and Mennatallah El-Assady. See the `license <LICENSE>`_.
