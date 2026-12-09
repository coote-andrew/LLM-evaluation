A few updates needed from further testing.

1. All exports should be in Excel, not CSV form - many of these have large blocks of text and are breaking on export as the new lines are being carried over

2. Export should have an option to expand out the output of the json where possible - eg if the structure is the same for all the rows - then export raw_response should be Key = column, value = row

3. Editing the prompt should be a larger box. It should be much wider and taller and should have a copy button

4. It would be cool to be able to mark a column as the "id" - and when you do evaluations you see that value as well so you can see which one is being run. It'd be cool as well to click a button and have a modal appear with the original data and returned responses side by side

5. I don't understand the sensitivity/specificity fields in evaluation. We need to make that more intuitive. Talk me through more of this

6. It'd be nice to be able to expand a run - say you do the first 10, it'd be nice to be able to run from 11th onwards

7. We should make it so you can pick a number of rows to do in a run OR you can comma separate rows you want (with syntax 1,2,3-7,8,9 etc), with client and server side validation

8. I'd like to be able to edit values in the underlying data manually. It doesn't need to be super flashy, but it's frustrating if a human evaluation has an error and it runs the same way each time - and exporting and reimporting is frustrating. Remember, there could be 100s of thousands of rows, so we need an efficient way to get to a place and field

9. It'd be nice to be able to do and save evaluation in the system. Lets say you upload a document, you should be able to enter your human evaluation directly to the data so it can be used again. ie you should be able to name columns and have those appear for each row in the data set and enter the data there. There should be options for lists, boolean. Fields should be able to be skipped or empty. There should then be an option in a run to only run on rows with an evaluation

It'd be cool to be able to make a more complex run
- the run could be something like:
prompt 1 x model 1
then prompt 2 x model 1
then prompt 3 x model 1
then prompt 4 x model 1
then prompt 2 x model 2
then prompt 3 x model 3
etc etc
then be able to compare between the values system

we should make the outputs more optimised for large blocks of text. At the moment the fields are quite narrow, but then expand out wide and move each other around. 